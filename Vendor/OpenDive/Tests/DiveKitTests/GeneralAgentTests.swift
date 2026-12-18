import XCTest
@testable import DiveKit

final class GeneralAgentTests: XCTestCase {
    func testPromptDoesNotSupplyATaskOrStrategy() async {
        let prompt = await Agent.systemPrompt().lowercased()
        for example in ["2048", "largest tile", "keyboard games", "google chrome", "never hunt for dock icons"] {
            XCTAssertFalse(prompt.contains(example), "Unexpected task-specific guidance: \(example)")
        }
        XCTAssertTrue(prompt.contains(CommandParser.reference.lowercased()))
    }

    func testUserSuppliedQueriesRemainLiteral() throws {
        for query in ["train times", "2048", "天气预报", "annual report 2026"] {
            XCTAssertEqual(try CommandParser.parse("url " + query)?.get(), .url(query))
        }
    }

    func testVoicePromptDoesNotClaimLocalInput() async {
        let prompt = await Agent.systemPrompt().lowercased()
        XCTAssertFalse(prompt.contains("direct voice control"))
        XCTAssertFalse(prompt.contains("arrow keys itself"))
        XCTAssertTrue(prompt.contains("act only by calling computer"))
    }

    func testOrdinarySpeechIsNotACommandList() {
        for text in ["left", "Left, left, up.", "向右", "左上角", "go right then down",
                     "write it down", "turn right", "please move the window to the left"] {
            XCTAssertNil(Agent.spokenCommands(text), text)
        }
    }

    func testDirectionalInputIsStillAvailableToTheTool() throws {
        for key in ["left", "right", "up", "down"] {
            let lines = Agent.lines("click 320,480\npress " + key)
            let parsed = try lines.compactMap { try CommandParser.parse($0)?.get() }
            XCTAssertEqual(parsed, [.click(x: 320, y: 480, button: .left, count: 1),
                                    .press(keys: [key], count: 1)])
        }
    }
}
