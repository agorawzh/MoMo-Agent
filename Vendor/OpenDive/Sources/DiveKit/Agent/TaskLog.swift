import Foundation

/// Per-task log: ~/Library/Logs/OpenDive/<time>/{log.jsonl, step-N.jpg}.
/// Never receives credentials.
///
/// Level (`defaults write io.opendive.agent logLevel off|metrics|debug`):
/// - `off`: nothing is written.
/// - `metrics` (default): timings, event types, command verbs and errors. No screenshots, and
///   no task, speech, transcript or typed text.
/// - `debug`: everything, including every screenshot the model saw.
public final class TaskLog: @unchecked Sendable {
    public enum Level: String { case off, metrics, debug }

    public static var level: Level {
        UserDefaults.standard.string(forKey: "logLevel").flatMap(Level.init(rawValue:)) ?? .metrics
    }

    public let folder: URL
    public let level: Level
    private let file: FileHandle?
    private let start = Date()
    private let frameLock = NSLock()
    private var frameCount = 0
    /// Disk writes happen here, off the agent's main actor.
    private let queue = DispatchQueue(label: "opendive.tasklog", qos: .utility)

    public static var root: URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/OpenDive")
    }

    /// Fields that can carry what the user said, typed or saw. Kept only at `debug`.
    static let contentKeys: Set<String> = ["text", "context", "commands", "speech", "output", "summary", "claim", "note", "message", "reason", "error", "transcript"]

    private static let verbs: Set<String> = [
        "open", "url", "move", "click", "doubleclick", "rightclick", "drag", "scroll",
        "type", "press", "hold", "release", "wait", "display", "confirm", "say", "done",
        "rect", "circle", "line", "arrow", "label", "clear"
    ]

    public init(task: String, level: Level = TaskLog.level) {
        self.level = level
        let stamp = ISO8601DateFormatter().string(from: Date()).replacingOccurrences(of: ":", with: "-")
        folder = Self.root.appendingPathComponent(stamp + "-" + UUID().uuidString.prefix(8))
        if level == .off {
            file = nil
        } else {
            try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            let url = folder.appendingPathComponent("log.jsonl")
            FileManager.default.createFile(atPath: url.path, contents: nil)
            file = try? FileHandle(forWritingTo: url)
        }
        event("task", ["text": task])
    }

    /// What a field becomes at the `metrics` level.
    static func redact(_ fields: [String: Any]) -> [String: Any] {
        var out = fields.filter { $0.value is NSNumber }
        if let key = fields["key"] as? String, ["left", "right", "up", "down"].contains(key) { out["key"] = key }
        for (key, value) in fields {
            if key == "line", let line = value as? String {
                // Keep the command verb ("click", "type"), drop its arguments.
                let verb = line.split(whereSeparator: { $0.isWhitespace }).first?.lowercased() ?? ""
                out[key] = Self.verbs.contains(verb) ? verb : "other"
            } else if contentKeys.contains(key), let text = value as? String {
                out[key] = "(\(text.count) chars)"
            }
        }
        return out
    }

    public func event(_ type: String, _ fields: [String: Any] = [:]) {
        guard let file else { return }
        var f = level == .debug ? fields : Self.redact(fields)
        f["type"] = type
        f["t"] = (Date().timeIntervalSince(start) * 1000).rounded() / 1000
        guard let data = try? JSONSerialization.data(withJSONObject: f, options: [.sortedKeys]) else { return }
        queue.async { file.write(data + Data("\n".utf8)) }
    }

    public func frame(_ step: Int, _ jpeg: Data) {
        recordFrame(step, metrics: ["bytes": jpeg.count], jpeg: jpeg)
    }

    /// Metrics must not force a JPEG encode for a discarded settle sample.
    func frame(_ step: Int, _ frame: Frame) {
        let elapsed = ProcessInfo.processInfo.systemUptime - frame.capturedAt
        recordFrame(step, metrics: ["captureMs": Int(elapsed * 1000)], jpeg: frame.jpeg)
    }

    private func recordFrame(_ step: Int, metrics: [String: Any], jpeg: @autoclosure () -> Data) {
        guard level != .off else { return }
        let number = frameLock.withLock { frameCount += 1; return frameCount }
        if number == 1 { event("firstFrame", ["ms": Int(Date().timeIntervalSince(start) * 1000)]) }
        var fields = metrics
        fields["step"] = step
        guard level == .debug else { return event("frame", fields) }
        let jpeg = jpeg()
        fields["bytes"] = jpeg.count
        event("frame", fields)
        let url = folder.appendingPathComponent("step-\(step)-\(number).jpg")
        queue.async { try? jpeg.write(to: url) }
    }
}
