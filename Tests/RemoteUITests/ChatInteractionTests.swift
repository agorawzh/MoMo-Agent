import XCTest
import UIKit

@MainActor final class ChatInteractionTests: XCTestCase {
    func testTabSwitchingWithLargeNotebook() async throws {
        let url = try XCTUnwrap(URL(string: "http://127.0.0.1:19277/test/status"))
        let data = try? await URLSession.shared.data(from: url).0
        let status = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        try XCTSkipUnless(status?["memory_count"] as? Int == 1_200,
                          "Start serve_chat_interaction_fixture.py --large-memory and seed its pairing file")
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = "5F12C378-A804-4E20-A46D-213FE37495AB"
        app.launchEnvironment["MOMO_UI_TEST_TIMELINE_FIXTURE"] = "chat"
        app.launchEnvironment["MOMO_UI_TEST_AVATAR_UNAVAILABLE"] = "1"
        app.launchArguments += ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN"]
        app.launch()
        defer { app.terminate() }
        if app.buttons["welcome.skip"].waitForExistence(timeout: 5) { app.buttons["welcome.skip"].tap() }
        if app.buttons["welcome.start"].waitForExistence(timeout: 5) { app.buttons["welcome.start"].tap() }
        if app.buttons["onboarding.finish"].waitForExistence(timeout: 5) { app.buttons["onboarding.finish"].tap() }
        XCTAssertTrue(app.tabBars.buttons["记忆"].waitForExistence(timeout: 20))
        app.tabBars.buttons["记忆"].tap()
        let row = app.buttons["remote.memoryRow.tab-memory-0"]
        XCTAssertTrue(row.waitForExistence(timeout: 30), app.debugDescription)
        capture(app, "Memory with 1200 notes")
        for _ in 0..<6 {
            for name in ["转录", "聊天", "记忆"] {
                let tab = app.tabBars.buttons[name]
                let start = ProcessInfo.processInfo.systemUptime
                tab.tap()
                let elapsed = ProcessInfo.processInfo.systemUptime - start
                print("Tab switch \(name): \(elapsed)s")
                XCTAssertLessThan(elapsed, 5, "Tab interaction must not wait for a full notebook rebuild")
                let content: XCUIElement
                switch name {
                case "聊天": content = app.textViews["remote.input"]
                case "记忆": content = row
                default: content = app.navigationBars["转录"]
                }
                XCTAssertTrue(content.waitForExistence(timeout: 5), app.debugDescription)
            }
        }
        XCTAssertTrue(row.isHittable)
        row.tap()
        XCTAssertTrue(app.buttons["remote.memoryInstructToggle"].waitForExistence(timeout: 5))
        capture(app, "Memory remains interactive after tab switching")
    }

    // Use serve_recording_reference_ui_fixture.py and seed its pairing file in the app's Documents directory.
    func testLongRecordingDiscussionShowsOneRemovableCard() async throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = "5F12C378-A804-4E20-A46D-213FE37495AC"
        app.launchEnvironment["MOMO_UI_TEST_TIMELINE_FIXTURE"] = "recording-reference"
        app.launchEnvironment["MOMO_UI_TEST_INITIAL_TAB"] = "transcripts"
        app.launchEnvironment["MOMO_UI_TEST_AVATAR_UNAVAILABLE"] = "1"
        app.launchArguments += ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN"]
        app.launch()
        defer { app.terminate() }
        if app.buttons["welcome.skip"].waitForExistence(timeout: 5) { app.buttons["welcome.skip"].tap() }
        if app.buttons["welcome.start"].waitForExistence(timeout: 5) { app.buttons["welcome.start"].tap() }
        if app.buttons["onboarding.finish"].waitForExistence(timeout: 5) { app.buttons["onboarding.finish"].tap() }
        let window = app.buttons.matching(NSPredicate(format: "identifier BEGINSWITH %@", "timeline.window.")).firstMatch
        XCTAssertTrue(window.waitForExistence(timeout: 25), app.debugDescription)
        window.tap()
        let discuss = app.buttons["transcript.discuss"]
        XCTAssertTrue(discuss.waitForExistence(timeout: 10), app.debugDescription)
        discuss.tap()
        let cards = app.descendants(matching: .any).matching(identifier: "assistant.recording-reference")
        XCTAssertTrue(cards.firstMatch.waitForExistence(timeout: 10))
        let remove = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "移除录音"))
        XCTAssertEqual(remove.count, 1)
        let input = app.textViews["remote.input"]
        XCTAssertTrue(input.exists)
        XCTAssertFalse((input.value as? String ?? "").contains("momoagent://source/"))
        remove.firstMatch.tap()
        XCTAssertFalse(cards.firstMatch.exists)
        app.tabBars.buttons["转录"].tap()
        if !discuss.exists { window.tap() }
        discuss.tap()
        XCTAssertTrue(cards.firstMatch.waitForExistence(timeout: 10))
        XCTAssertFalse((input.value as? String ?? "").contains("momoagent://source/"))
        capture(app, "One recording card for 500 selected spans")
        app.buttons["remote.send"].tap()
        XCTAssertFalse(app.staticTexts["请输入不超过 16 KB 的文字。"].exists)

        // Wait for Mac admission. The local echo alone does not establish that any attachment was sent.
        let url = try XCTUnwrap(URL(string: "http://127.0.0.1:19317/test/recording-selection"))
        var selection: [String] = []
        for _ in 0..<30 {
            let (data, _) = try await URLSession.shared.data(from: url)
            selection = try JSONDecoder().decode([String].self, from: data)
            if !selection.isEmpty { break }
            try await Task.sleep(for: .milliseconds(500))
        }
        let expected = (1...500).map { "5f12c378-a804-4e20-a46d-" + String(format: "%012d", $0) }
        XCTAssertEqual(selection.count, expected.count)
        XCTAssertEqual(Set(selection), Set(expected))
    }

    func testLiveVoiceEntryAndDraftShareTrailingControl() throws {
        let app = XCUIApplication()
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = "5F12C378-A804-4E20-A46D-213FE37495AB"
        app.launchEnvironment["MOMO_UI_TEST_TIMELINE_FIXTURE"] = "chat"
        app.launch()
        defer { app.terminate() }
        if app.buttons["welcome.skip"].waitForExistence(timeout: 5) { app.buttons["welcome.skip"].tap() }
        if app.buttons["welcome.start"].waitForExistence(timeout: 5) { app.buttons["welcome.start"].tap() }
        if app.buttons["onboarding.finish"].waitForExistence(timeout: 5) { app.buttons["onboarding.finish"].tap() }
        let live = app.buttons["assistant.liveVoice.open"]
        XCTAssertTrue(live.waitForExistence(timeout: 20))
        XCTAssertTrue(app.buttons["assistant.voice.start"].exists)
        live.tap()
        XCTAssertTrue(app.staticTexts["assistant.liveVoice.status"].waitForExistence(timeout: 5))
        if ProcessInfo.processInfo.environment["MOMO_LIVE_VOICE_SMOKE"] == "1" {
            let status = app.staticTexts["assistant.liveVoice.status"]
            let connected = XCTNSPredicateExpectation(
                predicate: NSPredicate(format: "label IN %@", ["正在听", "Listening", "MoMo 正在说话", "MoMo is speaking"]),
                object: status)
            XCTAssertEqual(XCTWaiter.wait(for: [connected], timeout: 35), .completed)
            let mute = app.buttons["assistant.liveVoice.mute"]
            XCTAssertTrue(mute.isEnabled)
            let before = mute.label
            mute.tap()
            XCTAssertNotEqual(mute.label, before)
        }
        capture(app, "MoMo live voice")
        app.buttons["assistant.liveVoice.end"].tap()
        XCTAssertTrue(live.waitForExistence(timeout: 5))
        let input = app.textViews["remote.input"]
        input.tap()
        input.typeText("A draft")
        XCTAssertFalse(live.exists)
        XCTAssertTrue(app.buttons["remote.send"].isEnabled)
        XCTAssertEqual(input.value as? String, "A draft")
    }

    func testVoiceInputKeepsDraftWhenCancelledOrLeavingChat() async throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = "5F12C378-A804-4E20-A46D-213FE37495AB"
        app.launchEnvironment["MOMO_UI_TEST_TIMELINE_FIXTURE"] = "chat"
        app.launchEnvironment["MOMO_UI_TEST_AVATAR_UNAVAILABLE"] = "1"
        app.resetAuthorizationStatus(for: .microphone)
        app.launch()
        defer { app.terminate() }
        if app.buttons["welcome.skip"].waitForExistence(timeout: 5) { app.buttons["welcome.skip"].tap() }
        if app.buttons["welcome.start"].waitForExistence(timeout: 5) { app.buttons["welcome.start"].tap() }
        if app.buttons["onboarding.finish"].waitForExistence(timeout: 5) { app.buttons["onboarding.finish"].tap() }
        let input = app.textViews["remote.input"]
        XCTAssertTrue(input.waitForExistence(timeout: 30), app.debugDescription)
        input.tap(); input.typeText("Keep this draft")
        let start = app.buttons["assistant.voice.start"]
        let cancel = app.buttons["assistant.voice.cancel"]
        let finish = app.buttons["assistant.voice.finish"]
        XCTAssertGreaterThanOrEqual(start.frame.width, 44)
        capture(app, "Voice input beside the editable draft")

        start.tap()
        let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        let allow = springboard.buttons.matching(NSPredicate(format: "label IN %@", ["Allow", "允许"])).firstMatch
        if allow.waitForExistence(timeout: 5) { allow.tap() }
        XCTAssertTrue(finish.waitForExistence(timeout: 10), app.debugDescription)
        XCTAssertFalse(app.buttons["remote.send"].exists)
        XCTAssertFalse(input.exists, "Keep the existing draft out of the recording panel.")
        capture(app, "Recording panel with draft hidden")
        cancel.tap()
        XCTAssertTrue(start.waitForExistence(timeout: 5))
        XCTAssertEqual(input.value as? String, "Keep this draft")

        start.tap()
        XCTAssertTrue(finish.waitForExistence(timeout: 10))
        app.buttons["remote.settings"].tap()
        app.buttons["完成"].firstMatch.tap()
        XCTAssertTrue(start.waitForExistence(timeout: 5))
        XCTAssertFalse(cancel.exists)
        XCTAssertEqual(input.value as? String, "Keep this draft")

        start.tap()
        XCTAssertTrue(finish.waitForExistence(timeout: 10))
        XCUIDevice.shared.press(.home)
        app.activate()
        XCTAssertTrue(start.waitForExistence(timeout: 5))
        XCTAssertFalse(cancel.exists)
        XCTAssertEqual(input.value as? String, "Keep this draft")
        capture(app, "Draft retained after backgrounding")

        app.terminate()
        app.resetAuthorizationStatus(for: .microphone)
        app.launch()
        XCTAssertTrue(start.waitForExistence(timeout: 10))
        start.tap()
        let deny = springboard.buttons.matching(NSPredicate(format: "label IN %@", ["Don’t Allow", "Don't Allow", "不允许"])).firstMatch
        XCTAssertTrue(deny.waitForExistence(timeout: 5), springboard.debugDescription)
        deny.tap()
        XCTAssertTrue(app.buttons["打开设置"].waitForExistence(timeout: 5))
        XCTAssertEqual(input.value as? String, "Keep this draft")
        XCTAssertFalse(finish.exists)
        capture(app, "Microphone permission denial preserves the draft")
        let (data, _) = try await URLSession.shared.data(from: URL(string: "http://127.0.0.1:19277/test/status")!)
        let receipt = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(receipt["submission_attempts"] as? Int, 0, "Dictation must not submit a message.")
    }

    func testChatDeliveryKeyboardAndDesktopHandoff() async throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = "5F12C378-A804-4E20-A46D-213FE37495AB"
        app.launchEnvironment["MOMO_UI_TEST_TIMELINE_FIXTURE"] = "chat"
        app.launchEnvironment["MOMO_UI_TEST_AVATAR_UNAVAILABLE"] = "1"
        app.launchArguments += ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN"]
        app.launch()
        if app.buttons["welcome.skip"].waitForExistence(timeout: 15) {
            app.buttons["welcome.skip"].tap()
            XCTAssertTrue(app.buttons["welcome.start"].waitForExistence(timeout: 10)); app.buttons["welcome.start"].tap()
        }
        if app.buttons["onboarding.finish"].waitForExistence(timeout: 15) { app.buttons["onboarding.finish"].tap() }
        let input = app.textViews["remote.input"]
        XCTAssertTrue(input.waitForExistence(timeout: 30), app.debugDescription)
        let avatar = app.buttons["personalAgent.avatar"]
        XCTAssertEqual(app.buttons.matching(identifier: "personalAgent.avatar").count, 1)
        XCTAssertEqual(avatar.frame.width, 144, accuracy: 1)
        XCTAssertGreaterThan(avatar.frame.midY, app.buttons["remote.settings"].frame.midY + 80)
        XCTAssertGreaterThan(try darkFraction(avatar.screenshot().image), 0.025, "Native MoMo must be visible when WebKit is unavailable")
        capture(app, "Large centered native MoMo before the first message")
        XCTAssertFalse(app.buttons["remote.memories"].exists)
        XCTAssertFalse(app.descendants(matching: .any)["remote.status"].exists)
        input.tap(); input.typeText("发送失败测试")
        app.buttons["remote.send"].tap()
        let retry = app.buttons["发送失败，点击重试"].firstMatch
        XCTAssertTrue(retry.waitForExistence(timeout: 15), app.debugDescription)
        capture(app, "Message failure beside retained outgoing bubble")
        retry.tap()
        XCTAssertTrue(app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@", "消息已收到")).firstMatch.waitForExistence(timeout: 15), app.debugDescription)
        try await Task.sleep(for: .milliseconds(700))
        XCTAssertFalse(app.staticTexts["助理正在回复"].exists)
        XCTAssertFalse(app.descendants(matching: .any)["remote.status"].exists)
        XCTAssertTrue(app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@", "处理好了")).firstMatch.waitForExistence(timeout: 15), app.debugDescription)
        XCTAssertEqual(app.buttons.matching(identifier: "personalAgent.avatar").count, 1)
        XCTAssertEqual(avatar.frame.width, 84, accuracy: 1)
        XCTAssertEqual(avatar.frame.midX, app.frame.midX, accuracy: 3)
        XCTAssertLessThan(abs(avatar.frame.midY - app.buttons["remote.settings"].frame.midY), 20)
        XCTAssertGreaterThan(try darkFraction(avatar.screenshot().image), 0.025)
        if #available(iOS 26, *) {
            let viewport = app.webViews["assistant.transcript"].firstMatch
            XCTAssertLessThan(viewport.frame.minY, app.staticTexts["personalAgent.name"].frame.maxY)
        }
        capture(app, "Aligned compact native MoMo after the first reply")
        capture(app, "Completed conversation bubbles without progress")
        input.tap(); input.typeText("保留这个草稿")
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        let transcript = app.descendants(matching: .any)["assistant.transcript"].firstMatch
        XCTAssertTrue(transcript.exists)
        transcript.swipeDown()
        await fulfillment(of: [XCTNSPredicateExpectation(predicate: NSPredicate { _,_ in !app.keyboards.firstMatch.exists }, object: nil)], timeout: 5)
        XCTAssertEqual(input.value as? String, "保留这个草稿")
        capture(app, "Keyboard dismissed with draft retained")
        app.buttons["remote.settings"].tap()
        XCTAssertTrue(app.buttons["settings.mac"].waitForExistence(timeout: 5), app.debugDescription)
        XCTAssertFalse(app.buttons["settings.memories"].exists)
        capture(app, "Settings without duplicate memory entry")
        app.buttons["完成"].firstMatch.tap()
        app.buttons["remote.desktop"].tap()
        let control = app.buttons["desktop.takeControl"]
        XCTAssertTrue(control.waitForExistence(timeout: 15), app.debugDescription)
        XCTAssertTrue(app.descendants(matching: .any)["desktop.preview"].firstMatch.waitForExistence(timeout: 10))
        capture(app, "Desktop preview before taking control")
        control.tap()
        let state = app.staticTexts["desktop.controlState"]
        await fulfillment(of: [XCTNSPredicateExpectation(predicate: NSPredicate { _,_ in state.label.contains("你正在控制") }, object: nil)], timeout: 10)
        app.descendants(matching: .any)["desktop.preview"].firstMatch.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
        try await Task.sleep(for: .milliseconds(500))
        control.tap()
        await fulfillment(of: [XCTNSPredicateExpectation(predicate: NSPredicate { _,_ in state.label.contains("MoMo 使用中") }, object: nil)], timeout: 10)
        let (data, _) = try await URLSession.shared.data(from: URL(string: "http://127.0.0.1:19277/test/status")!)
        let receipt = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(receipt["submission_attempts"] as? Int, 2)
        XCTAssertEqual(receipt["unique_operations"] as? Int, 1)
        XCTAssertGreaterThan(receipt["input_count"] as? Int ?? 0, 0)
        XCTAssertEqual(receipt["owner"] as? String, "agent")
        capture(app, "Human control explicitly returned to agent")
        app.buttons["关闭"].firstMatch.tap()
    }

    func testLongPressingBubblePresentsNativeIMessageContextMenu() async throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        let runID = ProcessInfo.processInfo.environment["MOMO_UI_TEST_CUSTOM_RUN_ID"] ?? UUID().uuidString
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = runID
        app.launchEnvironment["MOMO_UI_TEST_TIMELINE_FIXTURE"] = "chat"
        app.launchEnvironment["MOMO_UI_TEST_AVATAR_UNAVAILABLE"] = "1"
        app.launchArguments += ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN"]
        app.launch()
        defer { app.terminate() }
        if app.buttons["welcome.skip"].waitForExistence(timeout: 8) {
            app.buttons["welcome.skip"].tap()
            if app.buttons["welcome.start"].waitForExistence(timeout: 8) { app.buttons["welcome.start"].tap() }
        }
        if app.buttons["onboarding.finish"].waitForExistence(timeout: 8) { app.buttons["onboarding.finish"].tap() }
        let input = app.textViews["remote.input"]
        XCTAssertTrue(input.waitForExistence(timeout: 20), app.debugDescription)
        input.tap()
        input.typeText("测试原生气泡长按与局部文字选择体验")
        app.buttons["remote.send"].tap()

        let retry = app.buttons["发送失败，点击重试"].firstMatch
        if retry.waitForExistence(timeout: 8) { retry.tap() }

        let userBubble = app.webViews.staticTexts.containing(NSPredicate(format: "label CONTAINS %@", "测试原生气泡长按与局部文字选择体验")).firstMatch
        XCTAssertTrue(userBubble.waitForExistence(timeout: 12), app.debugDescription)
        let assistantBubble = app.webViews.staticTexts.containing(NSPredicate(format: "label CONTAINS %@", "处理好了")).firstMatch
        _ = assistantBubble.waitForExistence(timeout: 12)

        let transcript = app.descendants(matching: .any)["assistant.transcript"].firstMatch
        if app.keyboards.firstMatch.exists {
            transcript.swipeDown()
            _ = app.keyboards.firstMatch.waitForNonExistence(timeout: 3)
            try await Task.sleep(for: .milliseconds(600))
        }

        let userBubbleBefore = userBubble.frame
        let assistantBubbleBefore = assistantBubble.exists ? assistantBubble.frame : .zero

        userBubble.press(forDuration: 1.0)
        let copyAction = app.buttons["拷贝"]
        let selectTextAction = app.buttons["选择文本"]
        let appeared = copyAction.waitForExistence(timeout: 5)
        capture(app, "Native iMessage UIContextMenu on User Bubble")
        XCTAssertTrue(appeared, "Expected native iOS UIContextMenu '拷贝' button on long-press. Hierarchy:\n\(app.debugDescription)")
        XCTAssertTrue(selectTextAction.exists, "Expected '选择文本' action in UIContextMenu")

        selectTextAction.tap()
        let selectionOverlay = app.otherElements["assistant.bubbleSelectionOverlay"]
        let bubbleTarget = app.otherElements["assistant.bubbleSelectionTargetRect"]
        let leadingGrabber = app.otherElements["assistant.selectionKnob.leading"].firstMatch
        let trailingGrabber = app.otherElements["assistant.selectionKnob.trailing"].firstMatch

        XCTAssertTrue(leadingGrabber.waitForExistence(timeout: 1.5), "Expected instant Telegram-style leading selection knob without delay. Hierarchy:\n\(app.debugDescription)")
        XCTAssertTrue(trailingGrabber.exists, "Expected trailing selection knob")
        XCTAssertTrue(selectionOverlay.exists || bubbleTarget.exists, "Expected in-place bubble selection overlay")

        // Verify zero spacing/typography reflow on both the selected bubble and neighboring bubbles
        XCTAssertEqual(userBubble.frame.minY, userBubbleBefore.minY, accuracy: 0.5, "Activating text selection must never shift bubble Y spacing")
        XCTAssertEqual(userBubble.frame.height, userBubbleBefore.height, accuracy: 0.5, "Activating text selection must never reflow bubble height")
        if assistantBubble.exists && assistantBubbleBefore.height > 0 {
            XCTAssertEqual(assistantBubble.frame.minY, assistantBubbleBefore.minY, accuracy: 0.5, "Activating text selection must never shift neighboring bubble spacing")
        }

        let editCopyPredicate = NSPredicate(format: "label == %@", "拷贝")
        let editCopyItem = app.menuItems.matching(editCopyPredicate).firstMatch
        let editCopyButton = app.buttons.matching(editCopyPredicate).firstMatch
        await fulfillment(of: [XCTNSPredicateExpectation(predicate: NSPredicate { _, _ in
            editCopyItem.exists || editCopyButton.exists
        }, object: nil)], timeout: 3)
        capture(app, "In-Place Zero-Reflow Text Selection on User Bubble")
        XCTAssertFalse(app.navigationBars["选择文本"].exists, "Select Text must highlight in-place, never open a modal sheet")

        // Verify zero-hysteresis knob dragging updates selection smoothly without hanging
        let startCoord = trailingGrabber.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5))
        let targetHost = bubbleTarget.exists ? bubbleTarget : userBubble
        let dragTarget = targetHost.coordinate(withNormalizedOffset: CGVector(dx: 0.45, dy: 0.5))
        startCoord.press(forDuration: 0.05, thenDragTo: dragTarget)
        try await Task.sleep(for: .milliseconds(350))
        capture(app, "Responsive Knob Drag Partial Selection on User Bubble")

        // Verify double-tapping a word inside the bubble selects a word cleanly
        targetHost.coordinate(withNormalizedOffset: CGVector(dx: 0.35, dy: 0.5)).doubleTap()
        try await Task.sleep(for: .milliseconds(350))
        capture(app, "Double-Tap Word Selection on User Bubble")

        if editCopyItem.exists {
            editCopyItem.tap()
        } else if editCopyButton.exists {
            editCopyButton.tap()
        } else {
            app.coordinate(withNormalizedOffset: CGVector(dx: 0.2, dy: 0.65)).tap()
        }
        await fulfillment(of: [XCTNSPredicateExpectation(predicate: NSPredicate { _, _ in !leadingGrabber.exists }, object: nil)], timeout: 3)

        if assistantBubble.exists {
            let assistantBeforeSelect = assistantBubble.frame
            assistantBubble.press(forDuration: 1.0)
            XCTAssertTrue(selectTextAction.waitForExistence(timeout: 5), "Long-pressing assistant bubble should open context menu")
            selectTextAction.tap()
            XCTAssertTrue(leadingGrabber.waitForExistence(timeout: 1.5), "Expected instant selection knobs on assistant bubble")
            XCTAssertEqual(assistantBubble.frame.minY, assistantBeforeSelect.minY, accuracy: 0.5, "Assistant bubble Y must never shift on selection")
            XCTAssertEqual(assistantBubble.frame.height, assistantBeforeSelect.height, accuracy: 0.5, "Assistant bubble height must never reflow on selection")
            try await Task.sleep(for: .milliseconds(350))
            capture(app, "In-Place Zero-Reflow Text Selection on Assistant Bubble")
            app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.72)).tap()
            await fulfillment(of: [XCTNSPredicateExpectation(predicate: NSPredicate { _, _ in !leadingGrabber.exists }, object: nil)], timeout: 3)
        }
    }
    private func darkFraction(_ image: UIImage) throws -> Double {
        let cg = try XCTUnwrap(image.cgImage), width = cg.width, height = cg.height
        var bytes = [UInt8](repeating: 0, count: width * height * 4)
        let context = try XCTUnwrap(CGContext(data: &bytes, width: width, height: height, bitsPerComponent: 8,
            bytesPerRow: width * 4, space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue))
        context.draw(cg, in: CGRect(x: 0, y: 0, width: width, height: height))
        let dark = stride(from: 0, to: bytes.count, by: 4).filter { bytes[$0] < 90 && bytes[$0 + 1] < 90 && bytes[$0 + 2] < 90 && bytes[$0 + 3] > 200 }.count
        return Double(dark) / Double(width * height)
    }
    private func capture(_ app: XCUIApplication, _ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot()); attachment.name = name; attachment.lifetime = .keepAlways; add(attachment)
    }

    func testTodayTabBottomAndLeftEdgeTapSwitchesToChat() async throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = "5F12C378-A804-4E20-A46D-213FE37495AB"
        app.launchEnvironment["MOMO_UI_TEST_TIMELINE_FIXTURE"] = "chat"
        app.launchArguments += ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN"]
        app.launch()
        defer { app.terminate() }

        if app.buttons["welcome.skip"].waitForExistence(timeout: 5) {
            app.buttons["welcome.skip"].tap()
            if app.buttons["welcome.start"].waitForExistence(timeout: 5) { app.buttons["welcome.start"].tap() }
        }
        if app.buttons["onboarding.finish"].waitForExistence(timeout: 8) { app.buttons["onboarding.finish"].tap() }

        let tabBar = app.tabBars.firstMatch
        XCTAssertTrue(tabBar.waitForExistence(timeout: 15), app.debugDescription)
        let todayTab = tabBar.buttons["今日"].firstMatch
        let chatTab = tabBar.buttons["聊天"].firstMatch
        let input = app.textViews["remote.input"]

        todayTab.tap()
        XCTAssertTrue(app.staticTexts["今日脉络"].waitForExistence(timeout: 10), app.debugDescription)

        // Tap bottom margin beneath "聊天" label (below floating capsule, inside tabBar frame).
        tabBar.coordinate(withNormalizedOffset: CGVector(dx: 0.14, dy: 0.85)).tap()
        XCTAssertTrue(input.waitForExistence(timeout: 6), "Bottom-edge tap beneath 聊天 tab must switch from Today to Chat")

        // Switch back to Today and tap left edge beside the pill.
        todayTab.tap()
        XCTAssertTrue(app.staticTexts["今日脉络"].waitForExistence(timeout: 8))
        tabBar.coordinate(withNormalizedOffset: CGVector(dx: 0.03, dy: 0.40)).tap()
        XCTAssertTrue(input.waitForExistence(timeout: 6), "Left-edge tap beside 聊天 pill must switch from Today to Chat")
        XCTAssertTrue(chatTab.exists)
    }

    func testChinesePinyinMiddleInsertionAcrossLowerThirdOfComposerPill() async throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = "5F12C378-A804-4E20-A46D-213FE37495AB"
        app.launchEnvironment["MOMO_UI_TEST_TIMELINE_FIXTURE"] = "chat"
        app.launchArguments += ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN"]
        app.launch()
        defer { app.terminate() }

        if app.buttons["welcome.skip"].waitForExistence(timeout: 5) {
            app.buttons["welcome.skip"].tap()
            if app.buttons["welcome.start"].waitForExistence(timeout: 5) { app.buttons["welcome.start"].tap() }
        }
        if app.buttons["onboarding.finish"].waitForExistence(timeout: 8) { app.buttons["onboarding.finish"].tap() }

        let tabBar = app.tabBars.firstMatch
        XCTAssertTrue(tabBar.waitForExistence(timeout: 15))
        tabBar.buttons["今日"].firstMatch.tap()
        XCTAssertTrue(app.staticTexts["今日脉络"].waitForExistence(timeout: 8))
        tabBar.buttons["聊天"].firstMatch.tap()

        let input = app.textViews["remote.input"]
        XCTAssertTrue(input.waitForExistence(timeout: 10))
        input.tap()
        let kb = app.keyboards.firstMatch
        XCTAssertTrue(kb.waitForExistence(timeout: 8))
        let spaceKey = kb.keys["空格"].exists ? kb.keys["空格"] : kb.keys["space"]
        let delKey = kb.keys["delete"]

        func clearInput() {
            let cur = input.value as? String ?? ""
            if !cur.isEmpty && cur != "发消息给 MoMo" {
                input.coordinate(withNormalizedOffset: CGVector(dx: 0.9, dy: 0.5)).tap()
                for _ in 0..<(cur.count + 4) { if delKey.exists { delKey.tap() } }
            }
        }
        func typePinyin(_ keys: [String], pick: String) {
            for k in keys { kb.keys[k].tap() }
            let candidate = app.staticTexts[pick].firstMatch
            if candidate.waitForExistence(timeout: 2) && candidate.isHittable { candidate.tap() }
            else if spaceKey.exists { spaceKey.tap() }
        }

        clearInput()
        let w = max(1.0, input.frame.width)
        for dy in [CGFloat(0.35), CGFloat(0.50), CGFloat(0.65)] {
            typePinyin(["n", "i", "h", "a", "o"], pick: "你好")
            input.coordinate(withNormalizedOffset: CGVector(dx: 19.0 / w, dy: dy)).tap()
            typePinyin(["h", "e", "n"], pick: "很")
            XCTAssertEqual(input.value as? String, "你很好", "Expected middle insertion at dy=\(dy), got \(String(describing: input.value))")
            clearInput()
        }
    }

    func testChatKeyboardExpandCollapseDragLoopStaysConsistent() async throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = "5F12C378-A804-4E20-A46D-213FE37495AB"
        app.launchEnvironment["MOMO_UI_TEST_TIMELINE_FIXTURE"] = "chat"
        app.launchEnvironment["MOMO_UI_TEST_AVATAR_UNAVAILABLE"] = "1"
        app.launchArguments += ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN"]
        app.launch()
        defer { app.terminate() }

        if app.buttons["welcome.skip"].waitForExistence(timeout: 5) {
            app.buttons["welcome.skip"].tap()
            if app.buttons["welcome.start"].waitForExistence(timeout: 5) { app.buttons["welcome.start"].tap() }
        }
        if app.buttons["onboarding.finish"].waitForExistence(timeout: 8) { app.buttons["onboarding.finish"].tap() }

        let input = app.textViews["remote.input"]
        XCTAssertTrue(input.waitForExistence(timeout: 15), app.debugDescription)
        let win = app.windows.firstMatch
        let winH = win.frame.height
        let baselineMaxY = input.frame.maxY
        let kb = app.keyboards.firstMatch

        let inputCoord = win.coordinate(withNormalizedOffset: CGVector(dx: 0.45, dy: (baselineMaxY - 22) / winH))
        let dragStart = win.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.34))
        let dragEnd = win.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.68))

        for cycle in 1...6 {
            inputCoord.tap()
            XCTAssertTrue(kb.waitForExistence(timeout: 4), "Cycle \(cycle): keyboard must present on composer tap")
            XCTAssertGreaterThan(kb.keys.count, 10, "Cycle \(cycle): keyboard must render live keys (not blank container)")
            XCTAssertGreaterThan(kb.frame.height, 140, "Cycle \(cycle): keyboard must have non-zero height")
            XCTAssertLessThan(input.frame.maxY, baselineMaxY - 120, "Cycle \(cycle): composer must lift above keyboard")

            dragStart.press(forDuration: 0.01, thenDragTo: dragEnd, withVelocity: .fast, thenHoldForDuration: 0)
            try await Task.sleep(for: .milliseconds(250))
            XCTAssertFalse(kb.exists, "Cycle \(cycle): downward drag on chat must dismiss keyboard cleanly")
            XCTAssertGreaterThan(input.frame.maxY, baselineMaxY - 24, "Cycle \(cycle): composer must return to baseline after collapse")
        }
    }

    func testScheduledTasksPanelAndComposerPrefill() async throws {
        let probeURL = try XCTUnwrap(URL(string: "http://127.0.0.1:19879/momo/v1/scheduled-tasks"))
        let probeResp = try? await URLSession.shared.data(from: probeURL)
        let probeStatus = (probeResp?.1 as? HTTPURLResponse)?.statusCode
        try XCTSkipUnless(probeStatus == 200 || probeStatus == 401,
                          "Start local scheduled tasks fixture gateway on 127.0.0.1:19879 and seed pairing file")
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = "5F12C378-A804-4E20-A46D-213FE37495AD"
        app.launchEnvironment["MOMO_UI_TEST_TIMELINE_FIXTURE"] = "chat"
        app.launchEnvironment["MOMO_UI_TEST_AVATAR_UNAVAILABLE"] = "1"
        app.launchArguments += ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN"]
        app.launch()
        defer { app.terminate() }

        if app.buttons["welcome.skip"].waitForExistence(timeout: 5) {
            app.buttons["welcome.skip"].tap()
            if app.buttons["welcome.start"].waitForExistence(timeout: 5) { app.buttons["welcome.start"].tap() }
        }
        if app.buttons["onboarding.finish"].waitForExistence(timeout: 8) { app.buttons["onboarding.finish"].tap() }

        let input = app.textViews["remote.input"]
        XCTAssertTrue(input.waitForExistence(timeout: 25), app.debugDescription)
        let tasksButton = app.buttons["remote.tasks"]
        XCTAssertTrue(tasksButton.waitForExistence(timeout: 10), app.debugDescription)
        try await Task.sleep(for: .milliseconds(900))
        capture(app, "iphone-01-chat-header")

        // 1. Open Tasks sheet -> Live tab
        tasksButton.tap()
        let scheduledTab = app.buttons["activeTasks.tab.scheduled"]
        XCTAssertTrue(scheduledTab.waitForExistence(timeout: 10), app.debugDescription)
        try await Task.sleep(for: .milliseconds(800))
        capture(app, "iphone-02-tasks-live-tab")

        // 2. Switch to Scheduled Tasks tab -> verify list & +定时 CTA
        scheduledTab.tap()
        let newBtn = app.buttons["activeTasks.scheduled.new"]
        XCTAssertTrue(newBtn.waitForExistence(timeout: 10), app.debugDescription)
        let firstTaskTitle = app.staticTexts["晚间承诺与思考复盘"]
        XCTAssertTrue(firstTaskTitle.waitForExistence(timeout: 10), app.debugDescription)
        try await Task.sleep(for: .milliseconds(400))
        capture(app, "iphone-03-tasks-scheduled-list")

        // 3. Open first scheduled task detail
        firstTaskTitle.tap()
        let editInChat = app.buttons["activeTasks.scheduled.detail.editInChat"]
        XCTAssertTrue(editInChat.waitForExistence(timeout: 10), app.debugDescription)
        try await Task.sleep(for: .milliseconds(400))
        capture(app, "iphone-04-tasks-scheduled-detail")

        // 4. Tap "让 MoMo 调整" -> sheet dismisses, composer prefills and focuses keyboard
        editInChat.tap()
        let kb = app.keyboards.firstMatch
        XCTAssertTrue(kb.waitForExistence(timeout: 8), "Composer must auto-focus keyboard after sheet dismissal")
        try await Task.sleep(for: .milliseconds(400))
        let prefilled = input.value as? String ?? ""
        XCTAssertTrue(prefilled.contains("晚间承诺与思考复盘"), "Expected task title in composer draft, got: \(prefilled)")
        XCTAssertTrue(prefilled.contains("每天 22:00"), "Expected schedule label in composer draft, got: \(prefilled)")
        capture(app, "iphone-05-adjust-prefill-focused")

        // 5. Reopen Tasks -> Scheduled -> tap "+ 定时" -> composer prefills new task draft
        tasksButton.tap()
        XCTAssertTrue(scheduledTab.waitForExistence(timeout: 10), app.debugDescription)
        scheduledTab.tap()
        XCTAssertTrue(newBtn.waitForExistence(timeout: 10), app.debugDescription)
        newBtn.tap()
        XCTAssertTrue(kb.waitForExistence(timeout: 8), "Composer must auto-focus keyboard after tapping +定时")
        try await Task.sleep(for: .milliseconds(400))
        let newDraft = input.value as? String ?? ""
        XCTAssertTrue(newDraft.contains("帮我建一个定时任务"), "Expected new task prompt in composer draft, got: \(newDraft)")
        capture(app, "iphone-06-new-task-prefill")
    }
}
