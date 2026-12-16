import AppKit
import ApplicationServices
import CryptoKit

/// One live call, one explicitly selected AX window. Never accepts input events.
@MainActor
final class VoiceWindow {
    private var call = ""
    private var digest = ""
    private var viewer: String?
    private var revision: String?
    private var window: WindowText?
    private var epoch = -1
    private var expires = ContinuousClock.now
    private var confirmed = false

    private func clear() {
        window = nil
        revision = nil
        confirmed = false
    }

    func handle(_ request: [String: Any], lease: () throws -> [String: Any]) async throws -> [String: Any] {
        let denied = ["status": "unavailable"]
        guard let id = request["call"] as? String, UUID(uuidString: id) != nil,
              let action = request["action"] as? String else { return denied }
        let bridge = request["actor"] as? String == "voice" && request["op"] as? String == "voice-bridge"
        if bridge, action == "open", let hash = request["digest"] as? String, hash.count == 64 {
            if call != id || digest != hash {
                clear()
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
        if bridge, action == "status" {
            return ["status": confirmed ? "shared" : "private", "viewer": viewer ?? "", "revision": revision ?? ""]
        }
        let current = try lease()
        let available = current["owner"] as? String == "agent" && current["agent_work"] == nil
        if bridge {
            guard action == "observe", confirmed, let source = window, let token = revision,
                  request["revision"] as? String == token else { return denied }
            guard available, current["epoch"] as? Int == epoch else { return ["status": "busy"] }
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
            if token == revision { clear() }
            return ["status": "private"]
        }
        guard available, let version = current["epoch"] as? Int else { return ["status": "busy"] }
        guard AXIsProcessTrusted() else { return ["status": "permission"] }
        if action == "preview" {
            clear()
            viewer = device
            revision = token
            epoch = version
            expires = .now.advanced(by: .seconds(30))
            let candidate = await Task.detached { WindowText.focused() }.value
            guard call == id, revision == token, let candidate else { return ["status": "window_changed"] }
            window = candidate
            return ["status": "preview", "app": candidate.app, "title": candidate.title]
        }
        guard action == "allow", token == revision, epoch == version, let source = window else { return denied }
        if !confirmed {
            let matches = await Task.detached { source.isCurrent(checkTitle: true) }.value
            guard matches, call == id, token == revision, .now < expires else { return ["status": "window_changed"] }
            confirmed = true
            expires = .now.advanced(by: .seconds(120))
        }
        return ["status": "shared", "app": source.app]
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

    private static func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
        var value: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success else { return nil }
        return value
    }

    static func focused() -> WindowText? {
        guard AXIsProcessTrusted(), let session = CGSessionCopyCurrentDictionary() as? [String: Any],
              session["CGSSessionScreenIsLocked"] as? Bool != true,
              session["kCGSSessionOnConsoleKey"] as? Bool == true,
              let app = NSWorkspace.shared.frontmostApplication else { return nil }
        let process = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(process, 0.2)
        guard let raw = attribute(process, "AXFocusedWindow"), CFGetTypeID(raw) == AXUIElementGetTypeID() else { return nil }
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

    private static func bounds(_ node: AXUIElement) -> CGRect? {
        guard let position = attribute(node, "AXPosition"), CFGetTypeID(position) == AXValueGetTypeID(),
              let size = attribute(node, "AXSize"), CFGetTypeID(size) == AXValueGetTypeID() else { return nil }
        var point = CGPoint.zero
        var dimensions = CGSize.zero
        guard AXValueGetValue(position as! AXValue, .cgPoint, &point),
              AXValueGetValue(size as! AXValue, .cgSize, &dimensions) else { return nil }
        return CGRect(origin: point, size: dimensions)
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
