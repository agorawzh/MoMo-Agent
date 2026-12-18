import AppKit

/// Resolves the requested application by name and opens it with LaunchServices.
public enum AppLauncher {
    static let aliases: [String: String] = [
        "chrome": "com.google.Chrome", "googlechrome": "com.google.Chrome", "谷歌浏览器": "com.google.Chrome",
        "safari": "com.apple.Safari", "finder": "com.apple.finder", "访达": "com.apple.finder",
        "terminal": "com.apple.Terminal", "终端": "com.apple.Terminal", "notes": "com.apple.Notes",
        "备忘录": "com.apple.Notes", "systemsettings": "com.apple.systempreferences", "系统设置": "com.apple.systempreferences",
    ]

    static func normalize(_ s: String) -> String {
        s.lowercased().replacingOccurrences(of: " ", with: "").replacingOccurrences(of: ".app", with: "")
    }

    public static func resolve(_ query: String) -> URL? {
        let q = normalize(query)
        if let id = aliases[q], let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: id) { return url }
        if q.contains("."), let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: query) { return url }
        let roots = ["/Applications", "/System/Applications", "/System/Applications/Utilities",
                     "/Applications/Utilities", NSHomeDirectory() + "/Applications"]
        var prefixMatch: URL?, partialMatch: URL?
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
                if normalized.contains(q) { return url }
                if prefixMatch == nil, normalized.contains(where: { $0.hasPrefix(q) }) { prefixMatch = url }
                if partialMatch == nil, normalized.contains(where: { $0.contains(q) }) { partialMatch = url }
            }
        }
        return prefixMatch ?? partialMatch
    }

    /// Opens or activates the app and waits up to 6 s for it to be frontmost.
    @MainActor public static func open(_ query: String) async throws -> String {
        guard let url = resolve(query) else { throw InputError("No installed app matches \"\(query)\".") }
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
