import AppKit
import FreefallCore

/// A streaming request cannot turn an arbitrary command into an approved input.
/// The host must still validate the frame, lease and bound element before execution.
public enum StreamAction {
    public static func isBrowser(_ identifier: String?) -> Bool {
        identifier.map(browsers.contains) == true
    }
    static let browsers: Set<String> = [
        "com.apple.Safari", "com.apple.SafariTechnologyPreview", "com.google.Chrome", "org.mozilla.firefox",
        "com.microsoft.edgemac", "com.brave.Browser", "company.thebrowser.Browser", "com.vivaldi.Vivaldi",
        "com.openai.atlas"
    ]

    public static func permits(_ method: String, command: Command, control: AXElementInfo?,
                               focus: String?, selection: NSRange?, searchMatches: Bool,
                               frontBundle: String? = nil) -> Bool {
        if let control, control.enabled == false { return false }
        switch (method, command) {
        case ("open", .open), ("scroll", .scroll), ("observe", .done), ("observe", .wait):
            return control == nil
        case ("navigate", .url(let address)):
            return control == nil && focus != "secure" && isBrowser(frontBundle)
                && Executor.webAddress(address, streaming: true)
        case ("navigate", .press(let keys, 1)):
            if keys == ["cmd", "t"] {
                return control == nil && focus != "secure" && isBrowser(frontBundle)
            }
            return control == nil && [["cmd", "f"], ["cmd", "l"], ["pageup"], ["pagedown"]].contains(keys)
        case ("search", .press(["return"], 1)):
            return control == nil && focus == "search" && searchMatches
        case ("type", .type(let text)):
            guard let control, AXNode.textRoles.contains(control.role), selection?.length == 0,
                  ["search", "text_field", "text_area"].contains(focus) else { return false }
            return !text.isEmpty && !text.unicodeScalars.contains { CharacterSet.controlCharacters.contains($0) }
        case ("focus", .click(.some, .some, .left, 1)), ("click", .click(.some, .some, .left, 1)):
            guard let control, control.layer == nil else { return false }
            if AXNode.textRoles.contains(control.role) { return true }
            guard method == "click", AXNode.pressRoles.contains(control.role) else { return false }
            let labels = [control.title, control.label, control.help].compactMap {
                $0?.trimmingCharacters(in: .whitespacesAndNewlines)
            }.filter { !$0.isEmpty }
            return !labels.isEmpty && !labels.contains(where: ActionRisk.requiresFinal)
        default: return false
        }
    }
}

/// Additional local checks for common irreversible actions. Not a universal classifier.
enum ActionRisk {
    static func requiresFinal(_ label: String) -> Bool {
        let text = label.lowercased()
        let confirmations = ["确认", "确定", "同意", "继续", "清空", "移除", "执行", "保存", "转发", "结算"]
        return (chinese + confirmations).contains(where: text.contains)
            || (verbs + ["ok", "confirm", "agree", "continue", "accept", "save", "remove"]).contains {
                text.range(of: "\\b" + NSRegularExpression.escapedPattern(for: $0) + "\\b",
                           options: .regularExpression) != nil
            }
    }
    private static let verbs = ["send", "delete", "erase", "empty trash", "pay", "buy", "purchase",
                                "allow", "grant access", "authorize", "share", "post", "reply all", "subscribe", "place order", "publish", "submit", "move to trash", "transfer money"]
    private static let chinese = ["允许", "授权", "共享", "订阅", "发送", "删除", "永久删除", "清空废纸篓", "付款", "支付", "购买", "提交", "发布", "确认下单", "转账"]

    static func riskyLabel(_ label: String) -> Bool {
        let text = label.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return verbs.contains { verb in
            guard text.hasPrefix(verb) else { return false }
            return text.dropFirst(verb.count).first.map { !$0.isLetter && !$0.isNumber } ?? true
        }
            || chinese.contains { text.hasPrefix($0) }
    }

    static func riskyShortcut(_ keys: [String]) -> Bool {
        let names = Set(keys.map { $0.lowercased() })
        if !names.isDisjoint(with: ["return", "enter"]) { return true }
        return !names.isDisjoint(with: ["cmd", "command", "meta", "super"])
            && !names.isDisjoint(with: ["delete", "backspace", "forwarddelete"])
    }

    static func retry<T>(_ read: (Float) -> T?) -> T? { read(0.06) ?? read(0.20) }

    static func focus(_ pid: pid_t) -> AXUIElement? {
        let app = AXUIElementCreateApplication(pid)
        return retry { timeout in
            AXUIElementSetMessagingTimeout(app, timeout)
            var raw: CFTypeRef?
            guard AXUIElementCopyAttributeValue(app, kAXFocusedUIElementAttribute as CFString, &raw) == .success,
                  let raw, CFGetTypeID(raw) == AXUIElementGetTypeID() else { return nil }
            return (raw as! AXUIElement)
        }
    }

    struct Hit {
        let element: AXUIElement
        let needsReview: Bool
        var label: String?
    }

    static func hit(_ point: CGPoint, pid: pid_t) -> Hit? {
        guard AXIsProcessTrusted(), pid != ProcessInfo.processInfo.processIdentifier else { return nil }
        let app = AXUIElementCreateApplication(pid)
        return retry { timeout in
            AXUIElementSetMessagingTimeout(app, timeout)
            var item: AXUIElement?
            guard AXUIElementCopyElementAtPosition(app, Float(point.x), Float(point.y), &item) == .success,
                  let leaf = item else { return nil }
            var owner: pid_t = 0
            guard AXUIElementGetPid(leaf, &owner) == .success, owner == pid else { return nil }
            for _ in 0..<4 {
                guard let node = item else { break }
                AXUIElementSetMessagingTimeout(node, timeout)
                var value: CFTypeRef?
                guard AXUIElementCopyAttributeValue(node, kAXRoleAttribute as CFString, &value) == .success,
                      let role = value as? String else { return nil }
                if [kAXButtonRole, kAXMenuItemRole, kAXMenuBarItemRole, "AXLink", "AXMenuButton"].contains(role) {
                    var labels = [String]()
                    for key in [kAXTitleAttribute, kAXDescriptionAttribute] {
                        let status = AXUIElementCopyAttributeValue(node, key as CFString, &value)
                        if status == .cannotComplete { return nil }
                        if status == .success, let label = value as? String, !label.isEmpty { labels.append(label) }
                    }
                    return Hit(element: node, needsReview: labels.isEmpty || labels.contains(where: riskyLabel), label: labels.joined(separator: " / "))
                }
                if role == kAXWindowRole || role == kAXApplicationRole { break }
                let status = AXUIElementCopyAttributeValue(node, kAXParentAttribute as CFString, &value)
                if status == .cannotComplete { return nil }
                guard status == .success, let value, CFGetTypeID(value) == AXUIElementGetTypeID() else { break }
                item = (value as! AXUIElement)
            }
            return Hit(element: leaf, needsReview: false)
        }
    }

    @MainActor static func requiresApproval(at point: CGPoint) -> Bool {
        guard let owner = ReviewTarget.windowAt(point)?.pid else { return true }
        return hit(point, pid: owner)?.needsReview ?? true
    }
}
