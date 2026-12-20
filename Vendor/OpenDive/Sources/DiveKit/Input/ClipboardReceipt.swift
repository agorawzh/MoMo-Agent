import AppKit
import UniformTypeIdentifiers

/// Keep non-text pasteboard data on the Mac. The host binds a receipt to the
/// current share and rechecks both focus and change count before dispatch.
public struct ClipboardReceipt {
    public let id: String
    public let kind: String
    public let count: Int

    public enum Capture {
        case object(ClipboardReceipt)
        case text(String, Int)
    }

    @MainActor public static func capture(_ board: NSPasteboard, after before: Int, id: String) -> Capture? {
        let count = board.changeCount
        guard count != before, let types = board.types else { return nil }
        let raw = Set(types.map(\.rawValue))
        let declared = raw.compactMap { UTType($0) }
        let kind: String
        if raw.contains("NSFilenamesPboardType") || declared.contains(where: { $0.conforms(to: .fileURL) }) {
            kind = "files"
        } else if !raw.isDisjoint(with: ["com.apple.pasteboard.promised-file-url",
                                        "com.apple.pasteboard.promised-file-content-type"]) {
            return nil  // A promised file may only have a preview.
        } else if declared.contains(where: { $0.conforms(to: .image) }) {
            kind = "image"
        } else {
            guard let text = board.string(forType: .string), !text.isEmpty, text.utf8.count <= 4000,
                  board.changeCount == count else { return nil }
            return .text(text, count)
        }
        guard board.changeCount == count else { return nil }
        return .object(Self(id: id, kind: kind, count: count))
    }

    @MainActor public func metadata(on board: NSPasteboard) -> [String: String]? {
        guard count == board.changeCount else { return nil }
        return ["id": id, "kind": kind]
    }

    public static func acceptsFocus(kind: String, role: String) -> Bool {
        kind == "text_area" || (kind == "other" && ["AXOutline", "AXList", "AXTable", "AXRow", "AXCell"].contains(role))
    }

    public static func endsWithCopy(_ lines: [String]) -> Bool {
        guard let last = lines.last, case .success(.press(let keys, 1))? = CommandParser.parse(last) else {
            return false
        }
        return keys.count == 2 && keys.contains("c") && keys.contains { KeyMap.modifier($0)?.flag == .maskCommand }
    }

    public static func containsPaste(_ lines: [String]) -> Bool {
        lines.contains { line in
            guard case .success(.press(let keys, _))? = CommandParser.parse(line) else { return false }
            return keys.contains("v") && keys.contains { KeyMap.modifier($0)?.flag == .maskCommand }
        }
    }
}
