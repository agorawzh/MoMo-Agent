import AppKit

/// Resolves the requested application by name and opens it with LaunchServices.
public enum AppLauncher {
    /// Only the local resolver can bind an open command to an installed app.
    public struct Target: Sendable {
        let name: String
        public let url: URL

        public init?(_ name: String, exactOnly: Bool) {
            guard let url = AppLauncher.resolve(name, exactOnly: exactOnly) else { return nil }
            self.name = name
            self.url = url
        }
    }

    static let aliases: [String: String] = [
        "chrome": "com.google.Chrome", "googlechrome": "com.google.Chrome", "谷歌浏览器": "com.google.Chrome",
        "safari": "com.apple.Safari", "finder": "com.apple.finder", "访达": "com.apple.finder",
        "terminal": "com.apple.Terminal", "终端": "com.apple.Terminal", "notes": "com.apple.Notes",
        "备忘录": "com.apple.Notes", "systemsettings": "com.apple.systempreferences", "系统设置": "com.apple.systempreferences",
    ]

    static func normalize(_ s: String) -> String {
        let name = s.lowercased().replacingOccurrences(of: " ", with: "")
        return name.hasSuffix(".app") ? String(name.dropLast(4)) : name
    }

    /// Unfinished speech may name a known bundle or one exact installed name.
    /// Only a complete request can use OpenDive's normal partial-name fallback.
    public static func resolve(_ query: String, exactOnly: Bool = false) -> URL? {
        let q = normalize(query)
        guard !q.isEmpty else { return nil }
        if let id = aliases[q], let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: id) { return url }
        if q.contains("."), let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: query) { return url }
        let roots = ["/Applications", "/System/Applications", "/System/Applications/Utilities",
                     "/Applications/Utilities", NSHomeDirectory() + "/Applications"]
        return resolveName(q, in: roots, exactOnly: exactOnly)
    }

    static func resolveName(_ q: String, in roots: [String], exactOnly: Bool) -> URL? {
        var exact: URL?, prefixMatch: URL?, partialMatch: URL?
        for root in roots {
            let items = (try? FileManager.default.contentsOfDirectory(at: URL(fileURLWithPath: root), includingPropertiesForKeys: nil)) ?? []
            for url in items where url.pathExtension == "app" {
                let bundle = Bundle(url: url)
                var names = [url.deletingPathExtension().lastPathComponent]
                for key in ["CFBundleDisplayName", "CFBundleName"] {
                    if let n = bundle?.object(forInfoDictionaryKey: key) as? String { names.append(n) }
                    if let n = bundle?.localizedInfoDictionary?[key] as? String { names.append(n) }
                }
                let normalized = names.map(normalize)
                if normalized.contains(q) {
                    if !exactOnly { return url }
                    if let exact, exact != url { return nil }
                    exact = url
                }
                if exactOnly { continue }
                if prefixMatch == nil, normalized.contains(where: { $0.hasPrefix(q) }) { prefixMatch = url }
                if partialMatch == nil, normalized.contains(where: { $0.contains(q) }) { partialMatch = url }
            }
        }
        return exact ?? prefixMatch ?? partialMatch
    }

    /// Opens or activates the app and waits up to 6 s for it to be frontmost.
    @MainActor public static func open(_ query: String) async throws -> String {
        guard let url = resolve(query) else { throw InputError("No installed app matches \"\(query)\".") }
        return try await open(url)
    }

    @MainActor static func open(_ url: URL) async throws -> String {
        let name = url.deletingPathExtension().lastPathComponent
        let id = Bundle(url: url)?.bundleIdentifier
        let config = NSWorkspace.OpenConfiguration()
        config.activates = true
        _ = try await NSWorkspace.shared.openApplication(at: url, configuration: config)
        for _ in 0..<60 {
            try Task.checkCancellation()
            if let id, NSWorkspace.shared.frontmostApplication?.bundleIdentifier == id {
                // A just-launched app may still be opening its first window.
                try await Task.sleep(nanoseconds: 300_000_000)
                return "\(name) is frontmost"
            }
            if let id { NSRunningApplication.runningApplications(withBundleIdentifier: id).first?.activate() }
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        return "\(name) launched but is not frontmost yet"
    }
}
