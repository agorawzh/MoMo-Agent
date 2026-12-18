import Foundation

/// Per paired device. OpenDive's digest is the commit marker for the most recent goal.
@MainActor public final class TaskCheckpoint {
    private let interrupted: InterruptedTask
    private let store: UserDefaults

    public init(viewer: String) {
        store = UserDefaults(suiteName: "com.momoagent.voice." + viewer)!
        interrupted = InterruptedTask(store: store)
    }

    public var request: String? {
        guard !store.bool(forKey: "inFlight") else { return nil }
        return interrupted.request
    }

    public var summary: String {
        let count = store.integer(forKey: "steps")
        let recent = store.stringArray(forKey: "recent") ?? []
        return "此前已回读 \(count) 批操作，最近动作：\(recent.joined(separator: "、"))。先检查当前画面，跳过已完成的步骤，禁止重复提交。"
    }

    public func begin(_ goal: String) {
        clear()
        correct(goal)
    }

    public func correct(_ goal: String) {
        store.set([goal], forKey: "launcherHistory")
        interrupted.mark(goal)
    }

    public func dispatched() {
        store.set(true, forKey: "inFlight")
    }

    public func observed(pending: Bool, actions: [String]) {
        guard store.bool(forKey: "inFlight"), !pending else { return }
        store.set(store.integer(forKey: "steps") + 1, forKey: "steps")
        store.set(actions.suffix(8).compactMap { $0.split(separator: " ").first.map(String.init) }, forKey: "recent")
        store.set(false, forKey: "inFlight")
    }

    public func clear() {
        interrupted.clear()
        for key in ["launcherHistory", "inFlight", "steps", "recent"] { store.removeObject(forKey: key) }
    }
}
