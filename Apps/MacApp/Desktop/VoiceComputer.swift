import AppKit
import DiveKit

/// One paired, explicitly authorized call. The Mac owns OpenDive and every pending input.
@MainActor
final class VoiceComputer {
    private let agent = DiveKit.Agent()
    private let companion = Companion()
    private let ink = InkOverlay()
    private let allowed: () -> Bool
    private var goal: String?
    private var admitted = Set<String>()
    private var decision: CheckedContinuation<String?, Never>?
    private var approval: CheckedContinuation<Bool, Never>?
    private var prompt: [String: Any]?
    private var output: [String: Any]?
    private var watchdog: Task<Void, Never>?
    private var lastContact = ContinuousClock.now
    private var ended = false
    private var activeDisplay: CGDirectDisplayID?
    private var activePID: pid_t?
    private var resumable = false

    init(allowed: @escaping () -> Bool) {
        self.allowed = allowed
        agent.settings.model = "Qwen"
        agent.isAuthorized = { [weak self] in self?.authorized == true }
        agent.decision = { [weak self] frame, context in await self?.ask(frame, context) }
        agent.authorizeBatch = { [weak self] frame, lines in
            guard let self else { return false }
            return await self.review(frame, lines)
        }
        agent.onConfirm = { [weak self] _, _, _ in self?.authorized == true }
        agent.onInk = { [weak self] event in self?.ink.handle(event) }
        agent.executor.input.onPointer = { [weak self] point in self?.companion.point(at: point) }
        agent.onTakeover = { [weak self] in self?.stop("你已接管电脑") }
        companion.onStop = { [weak self] in self?.stop("已停止操作") }
        companion.onClose = companion.onStop
        agent.onPhase = { [weak self] phase in self?.update(phase) }
    }

    private var authorized: Bool { !ended && allowed() }
    var stopped: Bool { ended }

    private func update(_ phase: DiveKit.Agent.Phase) {
        switch phase {
        case .connecting: companion.status("MoMo", working: true)
        case .thinking: companion.thinking(true)
        case .acting(let command): companion.acting(command)
        case .said(let text): companion.say(text)
        case .finished(let summary): complete(summary, failed: false)
        case .failed(let message): complete(message, failed: true)
        default: break
        }
    }

    private func complete(_ text: String, failed: Bool) {
        resumable = failed
        watchdog?.cancel()
        watchdog = nil
        output = ["status": failed ? "failed" : "finished", "answer": String(text.prefix(600))]
        companion.finish(text, error: failed)
        ink.handle(.clear(id: nil))
    }

    func stop(_ reason: String) {
        resumable = agent.running || resumable
        ended = true
        watchdog?.cancel()
        watchdog = nil
        agent.stop(nil)
        decision?.resume(returning: nil)
        decision = nil
        approval?.resume(returning: false)
        approval = nil
        prompt = nil
        output = ["status": "stopped", "answer": reason]
        companion.hide()
        ink.handle(.clear(id: nil))
    }

    private func watch() {
        watchdog?.cancel()
        watchdog = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .milliseconds(250)) } catch { return }
                guard let self else { return }
                if !authorized || lastContact.duration(to: .now) > .seconds(15) {
                    stop("共享已结束或连接已中断")
                    return
                }
            }
        }
    }

    private func ask(_ frame: Frame, _ context: String) async -> String? {
        guard authorized, frame.jpeg.count < 1_500_000 else { return nil }
        activeDisplay = frame.displayID
        activePID = NSWorkspace.shared.frontmostApplication?.processIdentifier
        return await withCheckedContinuation { continuation in
            decision = continuation
            output = ["status": "decide", "frame": UUID().uuidString.lowercased(),
                      "jpeg": frame.jpeg.base64EncodedString(), "context": context,
                      "system": DiveKit.Agent.systemPrompt()]
        }
    }

    private func review(_ frame: Frame, _ lines: [String]) async -> Bool {
        var needsApproval = false
        var actions = 0
        for line in lines {
            guard case .success(let command)? = CommandParser.parse(line) else { return false }
            if command.touchesDesktop { actions += 1 }
            switch command {
            case .ignored: return false
            case .type, .press, .click, .drag, .hold, .confirm, .url:
                needsApproval = true
            case .done:
                guard lines.count == 1 else { return false }
            default: break
            }
        }
        guard authorized, actions <= 8 else { return false }
        if needsApproval {
            companion.status("等待手机确认", working: true)
            let approved = await withCheckedContinuation { continuation in
                approval = continuation
                prompt = ["status": "review", "reviewID": UUID().uuidString.lowercased(),
                          "commands": lines.joined(separator: "\n"), "previewJPEG": frame.jpeg.base64EncodedString()]
            }
            guard approved else { return false }
            companion.status("MoMo", working: true)
        }
        guard authorized, activeDisplay == ScreenCapture.displayUnderPointer(),
              activePID == NSWorkspace.shared.frontmostApplication?.processIdentifier else { return false }
        if actions > 0 {
            guard let current = try? await ScreenCapture.capture(display: frame.displayID),
                  let change = FrameDiff.change(frame, current, region: CGRect(x: 0, y: 0, width: 1000, height: 1000)),
                  change < 3, authorized, activePID == NSWorkspace.shared.frontmostApplication?.processIdentifier
            else { return false }
        }
        return true
    }

    func phone(_ action: String, requestID: String?) async -> [String: Any] {
        if action == "review" {
            let end = ContinuousClock.now.advanced(by: .seconds(3))
            while prompt == nil, !ended, .now < end {
                do { try await Task.sleep(for: .milliseconds(150)) } catch { break }
            }
            guard authorized else { return ["status": "paused"] }
            return prompt ?? ["status": "waiting"]
        }
        guard authorized, let requestID, requestID == prompt?["reviewID"] as? String, let approval else {
            return ["status": "expired"]
        }
        if action == "decline" {
            stop("已取消这次操作")
            return ["status": "paused"]
        }
        self.approval = nil
        prompt = nil
        approval.resume(returning: true)
        return ["status": "reviewed"]
    }

    func exchange(_ request: [String: Any]) async -> [String: Any] {
        guard let id = request["goal"] as? String, UUID(uuidString: id) != nil,
              let kind = request["command"] as? String else { return ["status": "invalid"] }
        if kind == "cancel" || kind == "interrupt" {
            if goal == id {
                stop("已停止操作")
                if kind == "interrupt" { ended = false; goal = nil }
            }
            return ["status": "cancelled"]
        }
        guard authorized else { return output ?? ["status": "stopped"] }
        lastContact = .now
        if kind == "start" || kind == "resume" {
            guard let text = request["text"] as? String, !text.isEmpty, !agent.running, decision == nil,
                  admitted.insert(id).inserted else { return ["status": "busy"] }
            if kind == "resume" && (!resumable || !agent.canResume) { return ["status": "no_task"] }
            resumable = false
            goal = id
            output = nil
            watch()
            if kind == "resume" { agent.resume() } else { agent.start(text) }
        } else {
            guard goal == id else { return ["status": "stale"] }
            switch kind {
            case "step":
                guard let token = request["frame"] as? String, token == output?["frame"] as? String,
                      let commands = request["text"] as? String, let decision else { return ["status": "stale"] }
                output = nil
                self.decision = nil
                decision.resume(returning: commands)
            case "steer":
                guard let text = request["text"] as? String, agent.running, prompt == nil else { return ["status": "busy"] }
                agent.steer(text)
                if let decision {
                    self.decision = nil
                    output = nil
                    decision.resume(returning: "")
                }
            case "poll": break
            default: return ["status": "invalid"]
            }
        }
        let end = ContinuousClock.now.advanced(by: .milliseconds(1400))
        while output == nil, prompt == nil, .now < end, goal == id {
            do { try await Task.sleep(for: .milliseconds(40)) } catch { break }
        }
        guard goal == id else { return ["status": "stale"] }
        return output ?? ["status": prompt == nil ? "working" : "review"]
    }
}
