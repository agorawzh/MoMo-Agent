import CryptoKit
import Foundation

/// Link a pending request to the existing local input history without storing another
/// copy of the prompt. Never restore live sessions, approvals, screenshots or commands.
struct InterruptedTask {
    var store = UserDefaults.standard
    private let key = "task.pendingHistoryDigest"

    private func digest(_ text: String) -> Data {
        Data(SHA256.hash(data: Data(text.utf8)))
    }

    func mark(_ text: String) { store.set(digest(text), forKey: key) }
    func clear() { store.removeObject(forKey: key) }
    var request: String? {
        guard let target = store.data(forKey: key) else { return nil }
        return store.stringArray(forKey: "launcherHistory")?.last { digest($0) == target }
    }
}
