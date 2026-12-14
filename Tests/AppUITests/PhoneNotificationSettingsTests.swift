import XCTest

@MainActor
final class PhoneNotificationSettingsTests: XCTestCase {
    func testUnpairedPhoneCanReachNotificationConsent() {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["MOMO_UI_TEST_RUN_ID"] = UUID().uuidString
        app.launchArguments = ["-AppleLanguages", "(zh-Hans)"]
        app.launch()
        defer { app.terminate() }

        let skip = app.buttons["welcome.skip"]
        if skip.waitForExistence(timeout: 5) { skip.tap() }
        let start = app.buttons["welcome.start"]
        XCTAssertTrue(start.waitForExistence(timeout: 30))
        start.tap()
        let pairLater = app.buttons["稍后配对"]
        XCTAssertTrue(pairLater.waitForExistence(timeout: 10))
        pairLater.tap()
        let chat = app.tabBars.buttons["聊天"]
        XCTAssertTrue(chat.waitForExistence(timeout: 10))
        chat.tap()

        let settings = app.buttons["remote.settings"]
        XCTAssertTrue(settings.waitForExistence(timeout: 15))
        settings.tap()
        let notifications = app.buttons["settings.notifications"]
        XCTAssertTrue(notifications.waitForExistence(timeout: 5))
        notifications.tap()

        let consent = app.switches["settings.notifications.enabled"]
        XCTAssertTrue(consent.waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts["配对 Mac 后才能接收推送通知。"].exists)
        XCTAssertTrue(consent.isEnabled || app.buttons["打开系统设置"].exists,
                      "Offer either local consent or a recovery action if iOS has denied permission.")
    }
}
