import AppKit
import ApplicationServices
import CryptoKit
import DiveKit
import FreefallCore
import ScreenCaptureKit

/// A live call can share one window or the display under the pointer.
@MainActor
final class VoiceWindow {
    private var call = ""
    private var digest = ""
    private var viewer: String?
    private var revision: String?
    private var window: WindowText?
    private var wholeDisplay = false
    private var epoch = -1
    private var expires = ContinuousClock.now
    private static let leaseSeconds = 120
    private var confirmed = false
    private var canNavigate = false
    private var canBrowse = false
    private var computer: VoiceComputer?
    private var browse: BrowseAgent?
    private var browseWindow: WindowText?
    private var startedGoals = Set<UUID>()
    private var pending: Task<NavigationResult, Never>?
    private var receipts: [String: [String: Any]] = [:]
    private let ink = WindowInk()
    private var chromeProcess: AXUIElement?

    // Chromium debounces AXEnhancedUserInterface for two seconds. Repeated requests
    // during a call restart its timer, so make one request per Chrome process.
    private func prepareWebContent() {
        guard let app = NSWorkspace.shared.frontmostApplication,
              app.bundleIdentifier == "com.google.Chrome", AXIsProcessTrusted() else { return }
        let process = AXUIElementCreateApplication(app.processIdentifier)
        if let chromeProcess, CFEqual(chromeProcess, process) { return }
        AXUIElementSetMessagingTimeout(process, 0.1)
        AXUIElementSetAttributeValue(process, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
        chromeProcess = process
    }

    private func stopBrowsing() {
        browse?.stop()
        browse = nil
        browseWindow = nil
    }

    private func pause() {
        computer?.stop("已暂停电脑操作")
        computer = nil
        stopBrowsing()
        canBrowse = false
        canNavigate = false
        pending?.cancel()
        ink.clear()
    }

    private func clear() {
        pause()
        if let chromeProcess {
            AXUIElementSetAttributeValue(chromeProcess, "AXEnhancedUserInterface" as CFString, kCFBooleanFalse)
            self.chromeProcess = nil
        }
        window = nil
        wholeDisplay = false
        revision = nil
        confirmed = false
    }

    func handle(_ request: [String: Any], directory: URL, lease: () throws -> [String: Any]) async throws -> [String: Any] {
        let denied = ["status": "unavailable"]
        guard let id = request["call"] as? String, UUID(uuidString: id) != nil,
              let action = request["action"] as? String else { return denied }
        let bridge = request["actor"] as? String == "voice" && request["op"] as? String == "voice-bridge"
        if bridge, action == "open", let hash = request["digest"] as? String, hash.count == 64 {
            if call != id || digest != hash {
                clear()
                receipts.removeAll()
                startedGoals.removeAll()
                viewer = nil
                call = id
                digest = hash
            }
            return ["status": "ready"]
        }
        guard id == call else { return denied }
        if bridge, action == "close" {
            clear()
            call = ""
            digest = ""
            return ["status": "closed"]
        }
        if .now >= expires { clear() }
        if computer?.stopped == true { pause() }
        if bridge, action == "status" {
            var reply: [String: Any] = ["status": confirmed ? "shared" : "private", "viewer": viewer ?? "", "revision": revision ?? "",
                                        "navigation": canNavigate, "browse": canBrowse, "computer": computer?.stopped == false,
                                        "steering": computer?.direct == true,
                                        "stream_actions": computer?.direct == true]
            if let goal = computer?.interruptedGoal { reply["interrupted_goal"] = goal }
            if let source = computer?.availableText { reply["text_result"] = source }
            if let source = computer?.availableClipboard { reply["clipboard_result"] = source }
            return reply
        }
        let current = try lease()
        let available = current["owner"] as? String == "agent" && current["agent_work"] == nil
        if bridge {
            guard confirmed, let token = revision,
                  request["revision"] as? String == token else { return denied }
            if action == "pause" {
                pause()
                _ = await pending?.value
                return ["status": "paused"]
            }
            if action == "cancel_browse" {
                if browse?.id.uuidString.lowercased() == request["goal"] as? String {
                    stopBrowsing()
                    pending?.cancel()
                    _ = await pending?.value
                }
                return ["status": "cancelled"]
            }
            if action == "preobserve" || action == "preobserve_ax",
               let computer, computer.direct, wholeDisplay, canNavigate {
                guard available, current["epoch"] as? Int == epoch, pending == nil, WindowText.unlocked else {
                    return denied
                }
                prepareWebContent()
                let response: [String: Any]
                if action == "preobserve_ax" {
                    guard let observation = request["observation"] as? String else { return denied }
                    response = await computer.prepareGeometry(for: observation)
                } else {
                    response = await computer.prepareObservation()
                }
                guard call == id, revision == token, self.computer === computer, .now < expires,
                      WindowText.unlocked else { return denied }
                return response
            }
            if action == "computer", let computer, wholeDisplay, canNavigate {
                guard available, current["epoch"] as? Int == epoch, pending == nil, WindowText.unlocked else {
                    pause()
                    return ["status": "stopped"]
                }
                // Direct Dive returns before the browse branch below. A browser
                // opened after the grant also needs its web AX tree enabled.
                prepareWebContent()
                let response = await computer.exchange(request)
                guard call == id, revision == token, self.computer === computer, .now < expires,
                      WindowText.unlocked else { return denied }
                return response
            }
            guard available, current["epoch"] as? Int == epoch else { return ["status": "busy"] }
            guard WindowText.unlocked else { return ["status": "locked"] }
            if wholeDisplay && canNavigate { prepareWebContent() }
            if action == "browse" {
                guard wholeDisplay, canBrowse, canNavigate, pending == nil,
                      let goal = (request["goal"] as? String).flatMap(UUID.init(uuidString:)),
                      let command = request["command"] as? String else { return denied }
                if command == "start" {
                    guard startedGoals.insert(goal).inserted else { return ["status": "replay"] }
                    stopBrowsing()
                    ink.clear()
                    let agent = BrowseAgent(id: goal, display: ScreenCapture.displayUnderPointer())
                    browse = agent
                    let source = await Task.detached {
                        let focused = WindowText.onPointerDisplay()
                        // Opening the web accessibility subtree lazily publishes scroll bars and links.
                        _ = focused?.read()
                        return focused?.isCurrent(checkTitle: false) == true ? focused : nil
                    }.value
                    guard browse === agent, let source else { return ["status": "no_window"] }
                    guard canBrowse, .now < expires else { return denied }
                    browseWindow = source
                }
                guard let agent = browse, agent.id == goal, let source = browseWindow else { return denied }
                var effect = "start"
                if command != "start" {
                    guard ["up", "down", "find", "commits", "verify", "finish"].contains(command),
                          let frame = (request["frame"] as? String).flatMap(UUID.init(uuidString:)),
                          await agent.accept(frame, command: command), browse === agent,
                          .now < expires else { return ["status": "stale"] }
                    guard await Task.detached(operation: { source.isCurrent(checkTitle: false) }).value,
                          browse === agent, agent.active, .now < expires else { return ["status": "window_changed"] }
                    if command == "finish" {
                        stopBrowsing()
                        return ["status": "finished"]
                    }
                    if command != "verify" {
                        let target = request["target"] as? String ?? ""
                        guard command != "find" || (2...80).contains(target.count) else { return denied }
                        let task = Task.detached(priority: .userInitiated) { [epoch, expires] in
                            await source.perform(command, target: target, directory: directory, epoch: epoch, expires: expires)
                        }
                        pending = task
                        let result = await task.value
                        pending = nil
                        guard browse === agent, canBrowse, .now < expires else { return denied }
                        effect = result.status
                        if !["moved", "opened", "visible", "not_found", "ambiguous", "boundary", "unsupported", "incomplete"].contains(effect) {
                            return ["status": effect]
                        }
                    }
                }
                guard let snapshot = await agent.observe(after: effect == "moved" || effect == "opened"),
                      snapshot.frame.jpeg.count <= 1_500_000 else { return ["status": "capture_failed"] }
                let final = try lease()
                guard await Task.detached(operation: { source.isCurrent(checkTitle: false) }).value,
                      browse === agent, agent.active, .now < expires, final["owner"] as? String == "agent",
                      final["epoch"] as? Int == epoch, final["agent_work"] == nil else { return denied }
                return ["status": "ok", "scope": "display", "effect": effect,
                        "frame": snapshot.token.uuidString.lowercased(), "jpeg": snapshot.frame.jpeg.base64EncodedString()]
            }
            if action == "navigate" {
                guard let command = request["command"] as? String, ["up", "down", "find"].contains(command),
                      let operation = request["operation"] as? String, UUID(uuidString: operation) != nil else { return denied }
                if let previous = receipts[operation] { return previous }
                guard canNavigate else { return ["status": "read_only"] }
                guard pending == nil else { return ["status": "busy"] }
                stopBrowsing()
                let target = request["target"] as? String ?? ""
                guard command != "find" || (2...80).contains(target.count) else { return denied }
                let count = request["count"] as? Int ?? 1
                guard (1...5).contains(count), count == 1 || command != "find" else { return denied }
                receipts[operation] = ["status": "busy"]
                ink.clear()
                let task = Task.detached(priority: .userInitiated) { [epoch, expires, window, wholeDisplay] in
                    let source = wholeDisplay ? WindowText.onPointerDisplay() : window
                    guard let source else { return NavigationResult(status: "no_window") }
                    var completed = 0
                    var result = NavigationResult(status: "paused")
                    for _ in 0..<count {
                        guard !Task.isCancelled, .now < expires, source.isCurrent(checkTitle: true) else {
                            result = NavigationResult(status: "unverified")
                            break
                        }
                        result = await source.perform(command, target: target, directory: directory, epoch: epoch, expires: expires)
                        guard result.status == "moved" else { break }
                        completed += 1
                    }
                    result.completed = completed
                    return result
                }
                pending = task
                let result = await task.value
                pending = nil
                guard call == id, token == revision, confirmed, .now < expires else { return denied }
                let final = try lease()
                guard canNavigate, final["owner"] as? String == "agent", final["epoch"] as? Int == epoch,
                      final["agent_work"] == nil else {
                    receipts[operation] = ["status": "unverified"]
                    return ["status": "unverified"]
                }
                var marked = false
                if let mark = result.mark { marked = await ink.show(mark, expires: expires) }
                let reply: [String: Any] = ["status": result.status, "visual": result.visual,
                                            "marked": marked, "completed": result.completed]
                receipts[operation] = reply
                return reply
            }
            guard action == "observe" else { return denied }
            if wholeDisplay {
                guard CGPreflightScreenCaptureAccess() else { return ["status": "screen_permission"] }
                let display = ScreenCapture.displayUnderPointer()
                let frame: Frame
                do {
                    frame = try await ScreenCapture.capture(display: display, includeOwnWindows: true)
                } catch {
                    return ["status": "capture_failed"]
                }
                let final = try lease()
                guard call == id, token == revision, confirmed, wholeDisplay, .now < expires,
                      WindowText.unlocked, ScreenCapture.displayUnderPointer() == display,
                      final["epoch"] as? Int == epoch, final["owner"] as? String == "agent",
                      final["agent_work"] == nil else { return denied }
                // The private desktop IPC has a 3 MiB line limit including JSON/base64.
                guard frame.jpeg.count <= 1_500_000 else { return ["status": "capture_failed"] }
                return ["status": "ok", "scope": "display", "jpeg": frame.jpeg.base64EncodedString()]
            }
            guard let source = window else { return denied }
            let observation = await Task.detached(priority: .userInitiated) { source.read() }.value
            let final = try lease()
            guard call == id, token == revision, confirmed, .now < expires,
                  final["epoch"] as? Int == epoch, final["owner"] as? String == "agent",
                  final["agent_work"] == nil else { return denied }
            guard let observation else { return ["status": "window_changed"] }
            return ["status": "ok", "app": source.app, "title": observation.title,
                    "excerpt": observation.text, "coverage": "partial"]
        }
        guard request["op"] as? String == "voice-window", request["paired"] as? Bool == true,
              let device = request["viewer"] as? String, viewer == nil || viewer == device,
              let proof = request["proof"] as? String,
              SHA256.hash(data: Data(proof.utf8)).map({ String(format: "%02x", $0) }).joined() == digest,
              let token = request["revision"] as? String else { return denied }
        if action == "revoke" {
            if token == revision {
                clear()
                _ = await pending?.value
            }
            return ["status": "private"]
        }
        if action == "pause", token == revision, confirmed {
            pause()
            _ = await pending?.value
            return ["status": "paused"]
        }
        if action == "share_heartbeat" {
            guard token == revision, confirmed else { return ["status": "private"] }
            guard current["epoch"] as? Int == epoch, WindowText.unlocked,
                  !wholeDisplay || CGPreflightScreenCaptureAccess() else {
                clear()
                return ["status": "private"]
            }
            expires = .now.advanced(by: .seconds(Self.leaseSeconds))
            return ["status": computer?.direct == true ? "active" : canNavigate ? "shared_navigation" : "paused"]
        }
        if action == "computer_status" {
            guard token == revision, confirmed else { return ["status": "private"] }
            return ["status": computer?.direct == true ? "active" : "paused"]
        }
        if ["review", "approve", "decline"].contains(action) {
            guard token == revision, confirmed, let computer, !computer.stopped else { return ["status": "paused"] }
            let reply = await computer.phone(action, requestID: request["request_id"] as? String)
            guard call == id, token == revision, self.computer === computer, .now < expires else { return denied }
            if reply["status"] as? String == "paused" { pause() }
            return reply
        }
        guard available, let version = current["epoch"] as? Int else { return ["status": "busy"] }
        guard WindowText.unlocked else { return ["status": "locked"] }
        if action == "preview" || action == "preview_display" {
            clear()
            viewer = device
            revision = token
            epoch = version
            expires = .now.advanced(by: .seconds(30))
            if action == "preview_display" {
                guard CGPreflightScreenCaptureAccess() else { return ["status": "screen_permission"] }
                wholeDisplay = true
                return ["status": "preview", "scope": "display", "app": "Mac 整屏"]
            }
            guard AXIsProcessTrusted() else { return ["status": "permission"] }
            let candidate = await Task.detached { WindowText.focused() }.value
            guard call == id, revision == token, let candidate else { return ["status": "window_changed"] }
            window = candidate
            return ["status": "preview", "app": candidate.app, "title": candidate.title]
        }
        let computerAccess = action == "allow_computer" || action == "allow_computer_direct"
        guard action == "allow" || action == "allow_navigation" || ((action == "allow_browse" || computerAccess) && wholeDisplay),
              token == revision, epoch == version else { return denied }
        if !confirmed {
            if action != "allow" && !AXIsProcessTrusted() { return ["status": "permission"] }
            if wholeDisplay {
                guard CGPreflightScreenCaptureAccess() else { return ["status": "screen_permission"] }
            } else {
                guard let window else { return denied }
                let matches = await Task.detached { window.isCurrent(checkTitle: true) }.value
                guard matches, call == id, token == revision, .now < expires else { return ["status": "window_changed"] }
            }
            confirmed = true
            canBrowse = action == "allow_browse"
            canNavigate = action == "allow_navigation" || canBrowse
            if computerAccess {
                canNavigate = true
                computer = VoiceComputer(direct: action == "allow_computer_direct", viewer: device) { [weak self] in
                    guard let self, self.confirmed, self.revision == token, self.call == id, self.canNavigate,
                          .now < self.expires, WindowText.unlocked, AXIsProcessTrusted(),
                          CGPreflightScreenCaptureAccess() else { return false }
                    let file = directory.appendingPathComponent("lease.json")
                    guard FileManager.default.fileExists(atPath: file.path) else { return version == 0 }
                    guard let data = try? Data(contentsOf: file),
                          let state = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
                    return state["owner"] as? String == "agent" && state["epoch"] as? Int == version && state["agent_work"] == nil
                }
            }
            if canNavigate || !wholeDisplay { prepareWebContent() }
            expires = .now.advanced(by: .seconds(Self.leaseSeconds))
        }
        if let computer {
            return ["status": computer.direct ? "shared_direct" : "shared_computer", "app": "Mac · 跨应用",
                    "scope": "display", "leaseSeconds": Self.leaseSeconds]
        }
        return ["status": canNavigate ? "shared_navigation" : "shared", "app": window?.app ?? "Mac 整屏",
                "scope": wholeDisplay ? "display" : "window", "leaseSeconds": Self.leaseSeconds]
    }
}

private struct NavigationResult: Sendable {
    var status: String
    var completed = 0
    var visual = "unavailable"
    var mark: WindowMark?
}

/// The only strings sent to DiveKit's executor are generated drawing coordinates.
@MainActor
private final class WindowInk {
    private let overlay = InkOverlay()
    private var lifetime: Task<Void, Never>?
    private var generation = UUID()

    func clear() {
        generation = UUID()
        lifetime?.cancel()
        lifetime = nil
        overlay.handle(.clear(id: nil))
    }

    func show(_ mark: WindowMark, expires: ContinuousClock.Instant) async -> Bool {
        clear()
        let token = generation
        guard let initial = await Task.detached(operation: { mark.currentBox() }).value,
              generation == token, .now < expires else { return false }
        let drawn = await draw(initial, in: mark.window, token: token)
        guard generation == token else { return false }
        guard drawn, .now < expires else { clear(); return false }
        lifetime = Task { [weak self] in
            let deadline = min(expires, .now.advanced(by: .seconds(3)))
            while !Task.isCancelled, .now < deadline {
                do { try await Task.sleep(for: .milliseconds(100)) } catch { return }
                let box = await Task.detached { mark.currentBox() }.value
                if box != initial { break }
            }
            if !Task.isCancelled { self?.clear() }
        }
        return true
    }

    private func draw(_ box: CGRect, in window: CGRect, token: UUID) async -> Bool {
        let frame = Frame(jpeg: Data(), pixelSize: window.size, bounds: window, displayID: CGMainDisplayID())
        let rect = box.insetBy(dx: -5, dy: -4).intersection(window.insetBy(dx: 2, dy: 2))
        guard !rect.isEmpty, let a = frame.grid(rect.origin),
              let b = frame.grid(CGPoint(x: rect.maxX, y: rect.maxY)) else { return false }
        let y = a.y > 180 ? a.y : b.y
        let from = y == a.y ? max(0, y - 120) : min(1000, y + 120)
        let x = (a.x + b.x) / 2
        let lines = ["rect \(a.x),\(a.y) \(b.x),\(b.y) orange id target",
                     "arrow \(min(1000, x + 65)),\(from) \(x),\(y) orange id pointer"]
        let executor = DiveKit.Executor()
        executor.onInk = { [weak self] event in
            guard let self, self.generation == token else { return }
            self.overlay.handle(event)
        }
        let result = await executor.run(lines, on: frame, step: 0)
        return !result.failed && result.results.count == lines.count
    }
}

private struct WindowMark: @unchecked Sendable {
    let source: WindowText
    let node: AXUIElement
    let window: CGRect
    let viewport: CGRect
    let target: String

    func currentBox() -> CGRect? {
        guard source.isCurrent(checkTitle: true), WindowText.bounds(source.element) == window,
              let text = WindowText.attribute(node, "AXValue") as? String,
              text.localizedStandardContains(target), let frame = WindowText.bounds(node) else { return nil }
        let clipped = frame.intersection(viewport)
        return clipped.isEmpty ? nil : clipped
    }
}

/// Keep the AX object local. Only the control category travels with the observation.
struct VoiceFocus: @unchecked Sendable {
    let element: AXUIElement
    let kind: String
    let role: String
    let document: URL?
    let fullySelected: Bool

    static func read(pid: pid_t?) async -> VoiceFocus? {
        await Task.detached(priority: .userInitiated) { inspect(pid) }.value
    }

    private static func inspect(_ pid: pid_t?) -> VoiceFocus? {
        guard let pid, AXIsProcessTrusted() else { return nil }
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, 0.04)
        guard let raw = WindowText.attribute(app, kAXFocusedUIElementAttribute),
              CFGetTypeID(raw) == AXUIElementGetTypeID() else { return nil }
        let node = raw as! AXUIElement
        AXUIElementSetMessagingTimeout(node, 0.04)
        var attributes: CFArray?
        let keys = [kAXRoleAttribute, kAXSubroleAttribute, kAXPlaceholderValueAttribute]
        guard AXUIElementCopyMultipleAttributeValues(node, keys as CFArray, [], &attributes) == .success,
              let values = attributes as? [Any], values.count == keys.count,
              let role = values[0] as? String else { return nil }
        let subrole = values[1] as? String
        let placeholder = values[2] as? String ?? ""
        let kind: String
        if subrole == kAXSecureTextFieldSubrole {
            kind = "secure"
        } else if subrole == "AXSearchField" || role == "AXSearchField" {
            kind = "search"
        } else if [kAXTextFieldRole, kAXTextAreaRole, kAXComboBoxRole].contains(role) {
            if placeholder.localizedCaseInsensitiveContains("search") || placeholder.contains("搜索") {
                kind = "search"
            } else {
                kind = role == kAXTextAreaRole ? "text_area" : "text_field"
            }
        } else {
            kind = "other"
        }
        // A window title, PID or frame number cannot identify a document.
        // Only a file-backed AX document can establish a distinct destination.
        var document: URL?
        if kind == "text_field" || kind == "text_area",
           let rawWindow = WindowText.attribute(node, kAXWindowAttribute),
           CFGetTypeID(rawWindow) == AXUIElementGetTypeID() {
            let window = rawWindow as! AXUIElement
            AXUIElementSetMessagingTimeout(window, 0.04)
            if let value = WindowText.attribute(window, kAXDocumentAttribute) as? String,
               let url = URL(string: value), url.isFileURL, !url.path.isEmpty {
                document = url.standardizedFileURL
            }
        }
        var fullySelected = false
        if kind == "text_field" || kind == "text_area",
           let count = WindowText.attribute(node, kAXNumberOfCharactersAttribute) as? Int, count > 0,
           let selection = AXNode(node).selectedRange {
            fullySelected = selection.location == 0 && selection.length == count
        }
        return VoiceFocus(element: node, kind: kind, role: role, document: document, fullySelected: fullySelected)
    }
}

/// App-specific evidence from the frontmost window. Never expose text from the composer.
enum VoiceTargets {
    static func read(pid: pid_t, frame: Frame, bundle: String) async -> [String: [String: String]]? {
        await Task.detached(priority: .userInitiated) {
            let app = AXUIElementCreateApplication(pid)
            AXUIElementSetMessagingTimeout(app, 0.06)
            guard let raw = WindowText.attribute(app, kAXFocusedWindowAttribute),
                  CFGetTypeID(raw) == AXUIElementGetTypeID() else { return nil }
            let window = raw as! AXUIElement
            guard let bounds = WindowText.bounds(window) else { return nil }
            if bundle == "com.apple.Chess" {
                return chess(app, window: window, frame: frame)
            }
            guard bundle == "com.tencent.WeWorkMac" else { return nil }
            let point = CGPoint(x: bounds.midX + bounds.width * 0.1, y: bounds.maxY - bounds.height * 0.07)
            guard let node = hit(app, point), WindowText.attribute(node, kAXRoleAttribute) as? String == kAXTextAreaRole,
                  let owner = WindowText.attribute(node, kAXWindowAttribute), CFEqual(owner, window),
                  let box = WindowText.bounds(node), box.minY > bounds.midY, box.width > bounds.width * 0.3,
                  let grid = frame.grid(CGPoint(x: box.midX, y: box.midY)),
                  let count = WindowText.attribute(node, kAXNumberOfCharactersAttribute) as? Int else { return nil }
            let focused = WindowText.attribute(node, kAXFocusedAttribute) as? Bool == true
            var editor = ["point": "\(grid.x),\(grid.y)", "empty": String(count == 0), "focused": String(focused)]
            if count > 0, let value = WindowText.attribute(node, kAXValueAttribute) as? String, !value.isEmpty {
                editor["digest"] = SHA256.hash(data: Data(value.utf8)).map { String(format: "%02x", $0) }.joined()
            }
            return ["composer": editor]
        }.value
    }

    private static func hit(_ app: AXUIElement, _ p: CGPoint) -> AXUIElement? {
        var result: AXUIElement?
        guard AXUIElementCopyElementAtPosition(app, Float(p.x), Float(p.y), &result) == .success else { return nil }
        return result
    }

    private static func chess(_ app: AXUIElement, window: AXUIElement, frame: Frame) -> [String: [String: String]]? {
        guard let children = WindowText.attribute(window, kAXChildrenAttribute) as? [AXUIElement],
              let board = children.first(where: { (WindowText.attribute($0, kAXChildrenAttribute) as? [AXUIElement])?.count == 64 }),
              let cells = WindowText.attribute(board, kAXChildrenAttribute) as? [AXUIElement],
              let rect = WindowText.bounds(board) else { return nil }
        let title = WindowText.attribute(window, kAXTitleAttribute) as? String ?? ""
        var turn = ""
        if title.contains("白方走棋") || title.localizedCaseInsensitiveContains("white to move") { turn = "white" }
        if title.contains("黑方走棋") || title.localizedCaseInsensitiveContains("black to move") { turn = "black" }
        var pieces = [String: String]()
        var points = [String: String]()
        for cell in cells {
            guard let label = WindowText.attribute(cell, kAXDescriptionAttribute) as? String,
                  let square = label.components(separatedBy: ", ").last,
                  square.range(of: "^[a-h][1-8]$", options: .regularExpression) != nil,
                  let box = WindowText.bounds(cell) else { return nil }
            pieces[square] = label == square ? "" : String(label.dropLast(square.count + 2))
            // Some Chess builds report unflipped Cocoa Y. Verify the rounded point in Quartz space.
            for y in [2 * rect.midY - box.midY, box.midY] {
                guard let p = frame.grid(CGPoint(x: box.midX, y: y)),
                      let actual = hit(app, frame.point(Double(p.x), Double(p.y))),
                      WindowText.attribute(actual, kAXDescriptionAttribute) as? String == label else { continue }
                points[square] = "\(p.x),\(p.y)"
                break
            }
        }
        guard pieces.count == 64 else { return nil }
        return ["pieces": pieces, "points": points, "board": ["turn": turn]]
    }
}

/// Immutable AX reference. All cross-process accessibility calls run off the UI thread.
private final class WindowText: @unchecked Sendable {
    let element: AXUIElement
    let app: String
    let title: String

    init(_ element: AXUIElement, app: String) {
        self.element = element
        self.app = app
        title = Self.clean(Self.attribute(element, "AXTitle") as? String ?? "", limit: 120)
    }

    static func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
        var value: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success else { return nil }
        return value
    }

    static var unlocked: Bool {
        guard let session = CGSessionCopyCurrentDictionary() as? [String: Any] else { return false }
        return session["CGSSessionScreenIsLocked"] as? Bool != true &&
            session["kCGSSessionOnConsoleKey"] as? Bool == true
    }

    static func onPointerDisplay() -> WindowText? {
        guard let current = focused(), let frame = bounds(current.element),
              CGDisplayBounds(ScreenCapture.displayUnderPointer()).intersects(frame) else { return nil }
        return current
    }

    static func focused() -> WindowText? {
        guard AXIsProcessTrusted(), unlocked, let app = NSWorkspace.shared.frontmostApplication else { return nil }
        let process = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(process, 0.2)
        guard let raw = attribute(process, "AXFocusedWindow") ?? attribute(process, "AXMainWindow"),
              CFGetTypeID(raw) == AXUIElementGetTypeID() else { return nil }
        let window = raw as! AXUIElement
        guard attribute(window, "AXMinimized") as? Bool != true else { return nil }
        return WindowText(window, app: app.localizedName ?? "Mac")
    }

    func isCurrent(checkTitle: Bool) -> Bool {
        guard let other = Self.focused() else { return false }
        return CFEqual(element, other.element) && (!checkTitle || title == other.title)
    }

    private static func clean(_ text: String, limit: Int) -> String {
        let value = String(text.prefix(limit)).trimmingCharacters(in: .whitespacesAndNewlines)
        let sensitive = #"(?i)密码|验证码|密钥|口令|password|secret|bearer |api[ _-]?key|token[ :=]|[a-z0-9_-]{32,}|\b[0-9]{6,}\b"#
        return value.range(of: sensitive, options: .regularExpression) == nil ? value : ""
    }

    static func bounds(_ node: AXUIElement) -> CGRect? {
        guard let position = attribute(node, "AXPosition"), CFGetTypeID(position) == AXValueGetTypeID(),
              let size = attribute(node, "AXSize"), CFGetTypeID(size) == AXValueGetTypeID() else { return nil }
        var point = CGPoint.zero
        var dimensions = CGSize.zero
        guard AXValueGetValue(position as! AXValue, .cgPoint, &point),
              AXValueGetValue(size as! AXValue, .cgSize, &dimensions) else { return nil }
        return CGRect(origin: point, size: dimensions)
    }

    private struct ScrollArea {
        let element: AXUIElement
        let frame: CGRect
        let bar: AXUIElement?
        var position: Double? {
            guard let bar else { return nil }
            return (attribute(bar, "AXValue") as? NSNumber)?.doubleValue
        }
    }

    // A system-wide AX query can call our own overlay's AppKit hit test.
    @MainActor private func webHit(at point: CGPoint) -> sending AXUIElement? {
        let system = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(system, 0.06)
        var hit: AXUIElement?
        guard AXUIElementCopyElementAtPosition(system, Float(point.x), Float(point.y), &hit) == .success else { return nil }
        return hit
    }

    /// OpenDive targets the viewport under the pointer. Keep the action inside the granted window.
    private func scrollWebPage(_ command: String, viewport: CGRect, directory: URL, epoch: Int,
                               expires: ContinuousClock.Instant) async -> String {
        let point = CGPoint(x: viewport.midX, y: viewport.midY)
        guard isCurrent(checkTitle: true), let hit = await webHit(at: point),
              let window = Self.attribute(hit, "AXWindow"), CFEqual(window, element)
        else { return "window_changed" }
        let origin = Self.bounds(hit)?.minY
        if let error = await sendWheel(command, at: point, directory: directory, epoch: epoch, expires: expires) {
            return error
        }
        for _ in 0..<5 {
            guard !Task.isCancelled else { return "unverified" }
            try? await Task.sleep(for: .milliseconds(40))
            if let origin, let y = Self.bounds(hit)?.minY, (y - origin) * (command == "down" ? -1 : 1) > 2 {
                return isCurrent(checkTitle: true) ? "moved" : "unverified"
            }
        }
        return "wheel_sent"
    }

    @MainActor private func sendWheel(_ command: String, at point: CGPoint, directory: URL, epoch: Int,
                                      expires: ContinuousClock.Instant) async -> String? {
        let driver = DiveKit.InputDriver()
        driver.separatePointer = false
        driver.defaultSpeed = .fast
        guard !Task.isCancelled, .now < expires else { return "paused" }
        if let error = commit({ .success }, directory: directory, epoch: epoch, expires: expires) { return error }
        do {
            try await driver.scroll(at: point, direction: command == "down" ? .down : .up, notches: 1)
        } catch { return "unverified" }
        return nil
    }

    private static func scrollArea(_ node: AXUIElement, in window: CGRect) -> ScrollArea? {
        guard let frame = bounds(node), frame.intersects(window), frame.height > 60 else { return nil }
        var bar: AXUIElement?
        if let raw = attribute(node, "AXVerticalScrollBar"), CFGetTypeID(raw) == AXUIElementGetTypeID() {
            bar = (raw as! AXUIElement)
        }
        return ScrollArea(element: node, frame: frame.intersection(window), bar: bar)
    }

    private func commit(_ action: () -> AXError, directory: URL, epoch: Int,
                        expires: ContinuousClock.Instant) -> String? {
        // Serialize the single AX mutation with phone takeover and SuperAgent's lease.
        let lock = open(directory.appendingPathComponent("lease.lock").path, O_CREAT | O_RDWR, 0o600)
        guard lock >= 0 else { return "busy" }
        defer { close(lock) }
        guard flock(lock, LOCK_EX | LOCK_NB) == 0 else { return "busy" }
        defer { flock(lock, LOCK_UN) }
        let file = directory.appendingPathComponent("lease.json")
        if FileManager.default.fileExists(atPath: file.path) {
            guard let data = try? Data(contentsOf: file),
                  let state = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  state["owner"] as? String == "agent", state["epoch"] as? Int == epoch,
                  state["agent_work"] == nil else { return "busy" }
        } else if epoch != 0 { return "busy" }
        guard !Task.isCancelled, .now < expires else { return "paused" }
        let result = action()
        if result == .cannotComplete { return "unverified" }
        return result == .success ? nil : "unsupported"
    }

    /// Capture only the granted window. Full-display capture would include unrelated apps.
    private func capture() async -> Frame? {
        guard CGPreflightScreenCaptureAccess(), !Task.isCancelled, isCurrent(checkTitle: false),
              let bounds = Self.bounds(element), bounds.width > 1, bounds.height > 1 else { return nil }
        var pid: pid_t = 0
        guard AXUIElementGetPid(element, &pid) == .success else { return nil }
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            let matches = content.windows.filter {
                $0.owningApplication?.processID == pid && $0.windowLayer == 0 && $0.frame == bounds
            }
            guard matches.count == 1, let window = matches.first, !Task.isCancelled,
                  let display = content.displays.first(where: { $0.frame.intersects(bounds) }) else { return nil }
            let filter = SCContentFilter(desktopIndependentWindow: window)
            let config = SCStreamConfiguration()
            let scale = min(1, 720 / max(bounds.width, bounds.height))
            config.width = max(1, Int(bounds.width * scale))
            config.height = max(1, Int(bounds.height * scale))
            config.showsCursor = false
            config.ignoreShadowsSingleWindow = true
            let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
            guard !Task.isCancelled, isCurrent(checkTitle: false), Self.bounds(element) == bounds,
                  let jpeg = ScreenCapture.encodeJPEG(image) else { return nil }
            return Frame(jpeg: jpeg, pixelSize: CGSize(width: image.width, height: image.height),
                         bounds: bounds, displayID: display.displayID)
        } catch {
            // A revoked recording grant or a closing window leaves AX validation available.
            return nil
        }
    }

    func perform(_ command: String, target: String, directory: URL, epoch: Int,
                 expires: ContinuousClock.Instant) async -> NavigationResult {
        let before = await capture()
        var anchor: WindowMark?
        var viewport: CGRect?
        var status = navigate(command, target: target, directory: directory, epoch: epoch, expires: expires,
                              anchor: &anchor, viewport: &viewport)
        if let viewport {
            status = await scrollWebPage(command, viewport: viewport, directory: directory, epoch: epoch, expires: expires)
        }
        var result = NavigationResult(status: status)
        if status == "wheel_sent" {
            guard !Task.isCancelled, .now < expires, let before, let after = await capture(),
                  isCurrent(checkTitle: false),
                  FrameDiff.scrolled(before, after, down: command == "down")
            else { return NavigationResult(status: "unverified") }
            return NavigationResult(status: "moved", visual: "changed")
        }
        guard status == "moved" || status == "visible" else { return result }
        if status == "moved", let before, !Task.isCancelled, .now < expires, let after = await capture() {
            let region = FrameDiff.region(around: 500, 500, radius: 450)
            if let delta = FrameDiff.change(before, after, region: region) {
                result.visual = delta < 0.6 ? "quiet" : "changed"
                if delta < 0.6 {
                    // A settled animation can lag behind the AX update.
                    try? await Task.sleep(for: .milliseconds(90))
                    if !Task.isCancelled, .now < expires, let retry = await capture(),
                       let change = FrameDiff.change(before, retry, region: region), change >= 0.6 {
                        result.visual = "changed"
                    }
                }
            }
        }
        guard !Task.isCancelled, .now < expires, isCurrent(checkTitle: false) else {
            return NavigationResult(status: "unverified")
        }
        if let anchor {
            guard anchor.currentBox() != nil else { return NavigationResult(status: "unverified") }
            result.mark = anchor
        }
        return result
    }

    private func navigate(_ command: String, target: String, directory: URL, epoch: Int,
                          expires: ContinuousClock.Instant, anchor: inout WindowMark?, viewport: inout CGRect?) -> String {
        guard let start = Self.focused(), CFEqual(element, start.element),
              let window = Self.bounds(element) else { return "window_changed" }
        let deadline = ContinuousClock.now.advanced(by: .milliseconds(1400))
        let finding = command == "find"
        let history = command == "commits"
        var document: URL?
        var links: [(AXUIElement, URL)] = []
        var stack: [(AXUIElement, ScrollArea?)] = [(element, nil)]
        var areas = [ScrollArea]()
        var webViewport: CGRect?
        var matches: [(AXUIElement, ScrollArea)] = []
        var visited = 0
        while let (node, parent) = stack.popLast() {
            guard !Task.isCancelled else { return "paused" }
            visited += 1
            guard visited <= 1800, .now < deadline else { return "incomplete" }
            guard let role = Self.attribute(node, "AXRole") as? String,
                  !["AXToolbar", "AXMenuBar", "AXTextField", "AXSecureTextField", "AXComboBox"].contains(role)
            else { continue }
            var area = parent
            if role == "AXWebArea", let web = Self.scrollArea(node, in: window) {
                if webViewport == nil { webViewport = web.frame }
                if area == nil { area = web }
                if !finding && !history { continue }
            }
            if role == "AXScrollArea" {
                guard let candidate = Self.scrollArea(node, in: window) else { continue }
                areas.append(candidate)
                if !finding && !history && candidate.bar != nil { continue }
                area = candidate
            }
            if history, let url = Self.attribute(node, "AXURL") as? URL,
               url.scheme == "https", url.host == "github.com" {
                if role == "AXWebArea" {
                    if document != nil && document != url { return "ambiguous" }
                    document = url
                } else if role == "AXLink", url.pathComponents.count >= 4,
                          url.pathComponents[3] == "commits" {
                    links.append((node, url))
                }
            }
            if finding, let area, role == "AXStaticText",
               let text = Self.attribute(node, "AXValue") as? String,
               Self.clean(text, limit: 1000).localizedStandardContains(target) {
                matches.append((node, area))
                if matches.count > 1 { return "ambiguous" }
            }
            if ["AXStaticText", "AXTextArea", "AXButton", "AXScrollBar"].contains(role) { continue }
            let children = Self.attribute(node, "AXChildren") as? [AXUIElement] ?? []
            guard children.count <= 1800 else { return "incomplete" }
            for child in children.reversed() { stack.append((child, area)) }
        }
        guard start.isCurrent(checkTitle: true) else { return "window_changed" }
        if history {
            guard let document, document.pathComponents.count >= 3 else { return "unsupported" }
            let repo = document.pathComponents.prefix(3)
            if document.pathComponents.dropFirst(3).first == "commits" { return "visible" }
            guard let (link, url) = links.first(where: { $0.1.pathComponents.prefix(3) == repo }),
                  Self.attribute(link, "AXURL") as? URL == url else { return "not_found" }
            let error = commit({
                AXUIElementPerformAction(link, "AXPress" as CFString)
            }, directory: directory, epoch: epoch, expires: expires)
            // The next frame and Qwen's verification establish whether the page loaded.
            return error ?? "opened"
        }
        if finding {
            guard let (node, area) = matches.first, let frame = Self.bounds(node) else { return "not_found" }
            anchor = WindowMark(source: start, node: node, window: window, viewport: area.frame, target: target)
            if area.frame.intersects(frame) { return "visible" }
            let error = commit({
                AXUIElementPerformAction(node, "AXScrollToVisible" as CFString)
            }, directory: directory, epoch: epoch, expires: expires)
            if let error { return error }
            return start.verify {
                guard let updated = Self.bounds(node),
                      let text = Self.attribute(node, "AXValue") as? String else { return false }
                return area.frame.intersects(updated) && text.localizedStandardContains(target)
            }
        }
        let sorted = areas.filter { $0.bar != nil }.sorted {
            $0.frame.width * $0.frame.height > $1.frame.width * $1.frame.height
        }
        guard let area = sorted.first, let bar = area.bar, let position = area.position,
              (0...1).contains(position) else {
            var pid: pid_t = 0
            let chrome = AXUIElementGetPid(element, &pid) == .success &&
                NSRunningApplication(processIdentifier: pid)?.bundleIdentifier == "com.google.Chrome"
            guard webViewport != nil || chrome else { return "unsupported" }
            viewport = webViewport ?? window
            return "wheel"
        }
        if sorted.count > 1, sorted[1].frame.width * sorted[1].frame.height > area.frame.width * area.frame.height * 0.8 {
            return "ambiguous"
        }
        let direction = command == "down" ? 1.0 : -1.0
        let children = Self.attribute(area.element, "AXContents") as? [AXUIElement] ?? []
        let height = children.compactMap { Self.bounds($0)?.height }.max() ?? 0
        let step = height > area.frame.height ? area.frame.height * 0.65 / (height - area.frame.height) : 0.08
        let next = min(1, max(0, position + direction * step))
        guard next != position else { return "boundary" }
        guard start.isCurrent(checkTitle: true), area.position == position else { return "window_changed" }
        let error = commit({
            AXUIElementSetAttributeValue(bar, "AXValue" as CFString, NSNumber(value: next))
        }, directory: directory, epoch: epoch, expires: expires)
        if let error { return error }
        return start.verify {
            guard let updated = area.position else { return false }
            return (updated - position) * direction > 0
        }
    }

    private func verify(_ moved: () -> Bool) -> String {
        for _ in 0..<5 {
            if Task.isCancelled { return "unverified" }
            Thread.sleep(forTimeInterval: 0.05)
            if moved() { return isCurrent(checkTitle: true) ? "moved" : "unverified" }
        }
        return "unverified"
    }

    func read() -> (title: String, text: String)? {
        guard let start = Self.focused(), CFEqual(start.element, element),
              let area = Self.bounds(element) else { return nil }
        let deadline = ContinuousClock.now.advanced(by: .milliseconds(950))
        var stack = [(element, area)]
        var lines = [String]()
        var visited = 0
        var remaining = 1800
        while let (node, clip) = stack.popLast(), visited < 520, remaining > 0, .now < deadline {
            visited += 1
            guard let role = Self.attribute(node, "AXRole") as? String,
                  !["AXTextField", "AXComboBox", "AXSecureTextField", "AXToolbar", "AXMenuBar"].contains(role),
                  Self.attribute(node, "AXHidden") as? Bool != true else { continue }
            if ["AXStaticText", "AXCheckBox", "AXHeading", "AXTextArea", "AXButton"].contains(role),
               let bounds = Self.bounds(node), bounds.intersects(clip) {
                var text = Self.attribute(node, "AXTitle") as? String ?? ""
                if role == "AXStaticText" { text = Self.attribute(node, "AXValue") as? String ?? text }
                if role == "AXTextArea" {
                    text = Self.attribute(node, "AXSelectedText") as? String ?? ""
                }
                if role == "AXCheckBox", let checked = Self.attribute(node, "AXValue") as? Int {
                    text += checked == 1 ? " [已勾选]" : " [未勾选]"
                }
                let line = Self.clean(text, limit: min(500, remaining))
                if !line.isEmpty, line != lines.last {
                    lines.append(line)
                    remaining -= line.count + 1
                }
            }
            if role == "AXTextArea" { continue }
            var childClip = clip
            if ["AXScrollArea", "AXWebArea"].contains(role), let frame = Self.bounds(node) {
                childClip = clip.intersection(frame)
                if childClip.isEmpty { continue }
            }
            let visible = Self.attribute(node, "AXVisibleChildren") as? [AXUIElement]
            let children = visible ?? Self.attribute(node, "AXChildren") as? [AXUIElement] ?? []
            for child in children.prefix(520).reversed() { stack.append((child, childClip)) }
        }
        guard start.isCurrent(checkTitle: true) else { return nil }
        return (start.title, lines.joined(separator: "\n"))
    }
}
