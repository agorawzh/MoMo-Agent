import AppKit
import DiveKit
import FreefallCore

/// A separate stream for one direct share. Only the latest sample retains full-resolution pixels.
@MainActor
private final class VoicePerception {
    private let stream = DesktopScreenStream(voice: true)
    private var sampling: Task<Void, Never>?
    private var latest: Frame?
    private var history: [Frame] = []
    private var lastUsed: TimeInterval = 0

    func start(allowed: @escaping @MainActor () -> Bool) {
        sampling = Task { [weak self, stream] in
            while !Task.isCancelled, self != nil, allowed() {
                let display = ScreenCapture.displayUnderPointer()
                let pid = NSWorkspace.shared.frontmostApplication?.processIdentifier
                let bounds = CGDisplayBounds(display)
                do {
                    let sample = try await stream.sample(on: display)
                    guard !Task.isCancelled, allowed() else { break }
                    if display == ScreenCapture.displayUnderPointer(), bounds == CGDisplayBounds(display),
                       pid == NSWorkspace.shared.frontmostApplication?.processIdentifier {
                        self?.record(Frame(image: sample.image, bounds: bounds, displayID: display,
                                           capturedAt: sample.capturedAt, frontPID: pid))
                    } else {
                        self?.reset()
                    }
                    try await Task.sleep(for: .milliseconds(200))
                } catch is CancellationError {
                    break
                } catch {
                    self?.reset()
                    await stream.stop()
                    do { try await Task.sleep(for: .seconds(1)) } catch { break }
                }
            }
            self?.reset()
            await stream.stop()
        }
    }

    func stop() {
        sampling?.cancel()
        sampling = nil
        reset()
    }

    private func reset() {
        latest = nil
        history.removeAll()
    }

    private func record(_ frame: Frame) {
        if latest?.frontPID != frame.frontPID || latest?.displayID != frame.displayID || latest?.bounds != frame.bounds {
            reset()
        }
        let cutoff = ProcessInfo.processInfo.systemUptime - 2
        history.removeAll { $0.capturedAt < cutoff }
        guard frame.capturedAt >= cutoff else { latest = nil; return }
        guard frame.capturedAt > (latest?.capturedAt ?? 0) else { return }
        latest = frame
        guard let small = frame.thumbnail() else { return }
        history.append(small)
        if history.count > 10 { history.removeFirst() }
    }

    func isSample(_ frame: Frame) -> Bool {
        history.contains { $0.capturedAt == frame.capturedAt }
    }

    func current(_ display: CGDirectDisplayID, since: TimeInterval, maxAge: TimeInterval) -> Frame? {
        guard let latest, latest.displayID == display, latest.bounds == CGDisplayBounds(display),
              latest.frontPID == NSWorkspace.shared.frontmostApplication?.processIdentifier,
              latest.capturedAt > max(since, lastUsed),
              ProcessInfo.processInfo.systemUptime - latest.capturedAt <= maxAge else { return nil }
        lastUsed = latest.capturedAt
        return latest
    }

    func changes(since start: TimeInterval, until frame: Frame, at focus: (x: Double, y: Double)?) -> Int {
        let samples = history.filter {
            $0.displayID == frame.displayID && $0.frontPID == frame.frontPID && $0.bounds == frame.bounds &&
            $0.capturedAt > start && $0.capturedAt <= frame.capturedAt
        }
        let region = focus.map { FrameDiff.region(around: $0.x, $0.y) } ?? CGRect(x: 0, y: 0, width: 1000, height: 1000)
        return zip(samples, samples.dropFirst()).filter { pair in
            (FrameDiff.change(pair.0, pair.1, region: region) ?? 0) >= 0.6
        }.count
    }
}

/// OpenDive owns the session and observation tickets. The voice gateway supplies Qwen tool results.
@MainActor
private final class CallTransport: LiveTransport {
    let events: AsyncStream<GeminiLive.Event>
    private let sink: AsyncStream<GeminiLive.Event>.Continuation
    private weak var host: VoiceComputer?

    init(host: VoiceComputer) {
        self.host = host
        (events, sink) = AsyncStream.makeStream(of: GeminiLive.Event.self)
    }

    func connect() { sink.yield(.ready) }
    func close(_ reason: String?) {
        if let reason { sink.yield(.closed(reason)) }
        sink.finish()
        host = nil
    }
    func sendFrame(_ jpeg: Data, text: String?, turnComplete: Bool) {
        host?.observe(jpeg, context: text ?? "")
    }
    func respond(id: String, output: String, frame: Data?) {
        if let frame { host?.observe(frame, context: output) }
    }
    func submit(_ commands: String, token: String, observation: String) {
        sink.yield(.toolCall(id: token, commands: commands, observationID: observation))
    }
    func sendText(_ text: String) { close("Unexpected text request") }
    func sendAudio(_ pcm: Data) {} // iPhone and ConvAI own call audio.
    func speechBoundary() {
        // RTC reports a VAD edge without a transcript. A turn marker resets heardThisTurn.
        sink.yield(.heard(""))
        sink.yield(.turnComplete)
    }
}

/// One paired, explicitly authorized call. The Mac owns OpenDive and every pending input.
@MainActor
final class VoiceComputer {
    private let agent = DiveKit.Agent()
    private let companion = Companion()
    private let ink = InkOverlay()
    private let allowed: () -> Bool
    let direct: Bool
    private var goal: String?
    private var admitted = Set<String>()
    private var transport: CallTransport?
    private var observationID: String?
    private var currentStep: String?
    private var verifying = false
    private let checkpoint: TaskCheckpoint
    private struct TaskReview {
        let id = UUID().uuidString.lowercased()
        let goal: String
        let text: String
    }
    private var prompt: TaskReview?
    private var approvedGoal: String?
    private var output: [String: Any]?
    private var watchdog: Task<Void, Never>?
    private var lastContact = ContinuousClock.now
    private var ended = false
    private var activeDisplay: CGDirectDisplayID?
    private var activePID: pid_t?
    private var resumable = false
    private var observing = false
    private var initialObservation: String?
    private var observationSequence = 0
    private var observationExpiry: Task<Void, Never>?
    private let vision = VoicePerception()
    private var captureAfter: TimeInterval = 0
    private var focus: VoiceFocus?
    private var documentTokens: [URL: String] = [:]
    private var prior: (token: String, frame: Frame)?
    private var frameGate = FrameGate()
    private var controls: FreefallCore.Observation?
    private var target: Int?
    private var requestedFocus: ElementBinding?
    private var elementMethod: String?
    private var streamedSearch: (field: AXUIElement, text: String)?
    private var streamApplication: AppLauncher.Target?
    private var openedEarly: URL?
    private var submittingSearch = false
    private var copyStart: (count: Int, pid: pid_t, goal: String)?
    private var copiedText: (value: String, count: Int)?
    private var capturedClipboard: ClipboardReceipt?
    private var textResult: (id: String, value: String, count: Int?)?
    private var clipboardResult: ClipboardReceipt?
    private var sourceRequest = ""
    private var pasteResult: String?
    private var collectingText = false

    var availableText: [String: String]? {
        guard direct, let textResult else { return nil }
        return ["id": textResult.id, "kind": textResult.count == nil ? "generated" : "copied"]
    }

    var availableClipboard: [String: String]? {
        guard direct, authorized else { return nil }
        return (capturedClipboard ?? clipboardResult)?.metadata(on: .general)
    }

    private func beginSource(_ text: String) {
        streamedSearch = nil
        submittingSearch = false
        sourceRequest = text.components(separatedBy: "本轮原话：").last ?? text
        copyStart = nil
        copiedText = nil
        capturedClipboard = nil
        collectingText = sourceRequest.range(of: "复制|複製|拷贝|拷貝|生成|写.*故事|剪切|(?i:\\bcopy\\b)", options: .regularExpression) != nil &&
            sourceRequest.range(of: "发给|发送|转发", options: .regularExpression) == nil
        if collectingText { textResult = nil }
    }

    private func publishText() {
        guard collectingText, direct, taskAuthorized, let goal else { return }
        if let copiedText {
            textResult = (goal, copiedText.value, copiedText.count)
            clipboardResult = nil
        } else if let capturedClipboard, capturedClipboard.id == goal {
            clipboardResult = capturedClipboard
            textResult = nil
        } else if let pid = activePID, NSRunningApplication(processIdentifier: pid)?.bundleIdentifier == "com.apple.Notes",
                  sourceRequest.range(of: "生成|写", options: .regularExpression) != nil {
            let typed = agent.executor.confirmed.compactMap { line -> String? in
                if case .success(.type(let value)) = CommandParser.parse(line) { return value }
                return nil
            }
            if typed.count == 1, let value = typed.first, !value.isEmpty, value.utf8.count <= 4000 {
                textResult = (goal, value, nil)
                clipboardResult = nil
            }
        }
    }

    init(direct: Bool, viewer: String, allowed: @escaping () -> Bool) {
        self.direct = direct
        checkpoint = TaskCheckpoint(viewer: viewer)
        self.allowed = allowed
        agent.settings.model = "Qwen"
        agent.settings.renewStepsOnProgress = direct
        agent.isAuthorized = { [weak self] in
            guard let self else { return false }
            return observing ? authorized : taskAuthorized
        }
        agent.settings.shareStartingAppOnly = false
        agent.settings.shareStartingDisplayOnly = true
        if direct {
            agent.captureFrame = { [weak self] display, application in
                if let self, application == nil, !self.verifying,
                   let sample = self.vision.current(display, since: self.captureAfter, maxAge: self.observing ? 0.25 : 0.08) {
                    return sample
                }
                return try await ScreenCapture.capture(display: display, application: application)
            }
            vision.start { [weak self] in self?.authorized == true }
        }
        agent.executor.input.separatePointer = false
        companion.separatePointer = agent.executor.input.separatePointer
        agent.executor.input.onPress = { [weak self] down in self?.companion.press(down) }
        agent.executor.taskAuthorization = { [weak self] in self?.taskAuthorized == true }
        agent.executor.onElementAction = { [weak self] method in self?.elementMethod = method }
        agent.transportFactory = { [weak self] _, _ in
            guard let self else { throw CancellationError() }
            let transport = CallTransport(host: self)
            self.transport = transport
            return transport
        }
        agent.authorizeBatch = { [weak self] frame, lines in
            guard let self else { return .deny(.authorization) }
            return await self.validateBatch(frame, lines)
        }
        agent.onConfirm = { [weak self] _, _, _ in self?.taskAuthorized == true }
        agent.onInk = { [weak self] event in self?.ink.handle(event) }
        agent.executor.input.onPointer = { [weak self] point in self?.companion.point(at: point) }
        agent.onTakeover = { [weak self] in self?.stop("你已接管电脑") }
        companion.onStop = { [weak self] in self?.stop("已停止操作") }
        companion.onClose = companion.onStop
        agent.onPhase = { [weak self] phase in self?.update(phase) }
    }

    private var authorized: Bool { !ended && allowed() }
    private var taskAuthorized: Bool { authorized && goal != nil && approvedGoal == goal }
    var stopped: Bool { ended }

    private func update(_ phase: DiveKit.Agent.Phase) {
        if observing {
            if phase == .listening { observationSequence += 1 }
            if case .failed = phase { endObservation() }
            return
        }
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

    private func recordIssue(failed: Bool) {
        if let currentStep {
            output?["step_id"] = currentStep
            if agent.reachedExecutor {
                output?["line_outcomes"] = agent.lineOutcomes
                if agent.lineOutcomes.contains("dispatched") { output?["dispatched"] = true }
                if let streamApplication, agent.lineOutcomes == ["dispatched"] { openedEarly = streamApplication.url }
            }
        }
        guard let issue = agent.lastIssue ?? (failed ? .agent_failed : nil) else { return }
        output?["reason"] = issue.rawValue
        output?["stage"] = issue == .agent_failed ? "agent" : agent.reachedExecutor ? "execution" : "preflight"
        if !agent.reachedExecutor && issue != .agent_failed { output?["dispatched"] = false }
        output?["retryable"] = !failed && agent.rejectedBeforeExecution && !agent.reachedExecutor
    }

    private func complete(_ text: String, failed: Bool) {
        requestedFocus = nil
        if !failed { publishText() }
        copiedText = nil
        copyStart = nil
        controls = nil
        target = nil
        prior = nil
        focus = nil
        if !failed { checkpoint.clear() }
        resumable = failed
        approvedGoal = nil
        watchdog?.cancel()
        watchdog = nil
        output = ["status": failed ? "failed" : "finished", "answer": String(text.prefix(600))]
        output?["element_method"] = elementMethod
        elementMethod = nil
        recordIssue(failed: failed)
        if !failed, clipboardResult?.id == goal, let metadata = clipboardResult?.metadata(on: .general) {
            output?["clipboard_result"] = metadata
        }
        capturedClipboard = nil
        companion.finish(text, error: failed)
        ink.handle(.clear(id: nil))
    }

    func stop(_ reason: String, interrupt: Bool = false) {
        requestedFocus = nil
        copiedText = nil
        capturedClipboard = nil
        copyStart = nil
        if !interrupt {
            textResult = nil
            clipboardResult = nil
        }
        controls = nil
        target = nil
        frameGate.reset()
        if !interrupt { vision.stop() }
        prior = nil
        focus = nil
        endObservation()
        resumable = prompt == nil && (agent.running || resumable)
        approvedGoal = nil
        ended = true
        watchdog?.cancel()
        watchdog = nil
        agent.stop(nil)
        transport = nil
        observationID = nil
        prompt = nil
        output = ["status": "stopped", "answer": reason]
        companion.hide()
        ink.handle(.clear(id: nil))
        if interrupt { ended = false; goal = nil }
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

    var interruptedGoal: String? {
        guard direct, approvedGoal == nil, prompt == nil else { return nil }
        return checkpoint.request
    }

    private func endObservation() {
        guard observing else { return }
        observing = false
        observationExpiry?.cancel()
        observationExpiry = nil
        agent.stop(nil)
        transport = nil
    }

    func prepareObservation() async -> [String: Any] {
        guard direct, authorized, !resumable, approvedGoal == nil, prompt == nil,
              observing || !agent.running else { return ["status": "busy"] }
        let sequence = observationSequence
        let previous = observing ? agent.currentFrame?.observationID : nil
        if !observing {
            observing = true
            agent.startVoice()
        } else if agent.voiceActive {
            transport?.speechBoundary()
        }
        observationExpiry?.cancel()
        observationExpiry = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(8)) } catch { return }
            self?.endObservation()
        }
        let deadline = ContinuousClock.now.advanced(by: .seconds(1))
        while observing, observationSequence == sequence, .now < deadline {
            do { try await Task.sleep(for: .milliseconds(10)) } catch { return ["status": "unavailable"] }
        }
        guard observing, authorized, observationSequence != sequence, let frame = agent.currentFrame,
              frame.displayID == ScreenCapture.displayUnderPointer(),
              frame.frontPID == NSWorkspace.shared.frontmostApplication?.processIdentifier,
              !frame.jpeg.isEmpty, frame.jpeg.count < 1_500_000 else { return ["status": "unavailable"] }
        return ["status": "ok", "jpeg": frame.jpeg.base64EncodedString(),
                "observation": frame.observationID, "system": DiveKit.Agent.systemPrompt(),
                "reused": previous == frame.observationID, "ax_geometry": true]
    }

    /// Optional speculative read. Never replace the live controls or issue an
    /// input binding from this table. A real start can supersede it at any await.
    func prepareGeometry(for token: String) async -> [String: Any] {
        let stale = ["status": "stale"]
        guard observing, direct, authorized, let frame = agent.currentFrame,
              token == frame.observationID, let pid = frame.frontPID,
              frame.displayID == ScreenCapture.displayUnderPointer(),
              pid == NSWorkspace.shared.frontmostApplication?.processIdentifier else { return stale }
        async let focused = VoiceFocus.read(pid: pid)
        let table = await FreefallCore.Observation.read(pid: pid, token: token, bounds: frame.bounds)
        let focus = await focused
        guard observing, authorized,
              agent.currentFrame?.observationID == token,
              frame.displayID == ScreenCapture.displayUnderPointer(),
              pid == NSWorkspace.shared.frontmostApplication?.processIdentifier else { return stale }
        guard let focus, focus.kind != "secure" else { return ["status": "unavailable", "reason": "focus"] }
        guard let table else { return ["status": "unavailable", "reason": "controls"] }
        var rows = [[String: Any]]()
        for n in 1...ElementOrdering.defaultLimit {
            guard let item = table.control(n) else { continue }
            guard item.layer == nil else { return ["status": "unavailable", "reason": "overlay"] }
            rows.append(["n": n, "role": item.role, "x": item.x, "y": item.y,
                         "w": item.w, "h": item.h, "enabled": item.enabled ?? true])
        }
        let geometry: [String: Any] = [
            "table": token, "frame_seq": 0, "frame": [1000, 1000], "elements": rows,
            "truncated": table.truncated, "focused": table.focused ?? 0
        ]
        return ["status": "ok", "frame": token, "focus": focus.kind, "ax": geometry,
                "has_selection": (table.selection?.length ?? 0) > 0]
    }

    fileprivate func observe(_ jpeg: Data, context: String) {
        if observing { return }
        guard taskAuthorized, let frame = agent.currentFrame,
              !jpeg.isEmpty, jpeg.count < 1_500_000 else {
            stop("无法读取本次授权的画面")
            return
        }
        activeDisplay = frame.displayID
        activePID = frame.frontPID
        if let copy = copyStart {
            copyStart = nil
            if copy.goal == goal, copy.pid == activePID, !agent.rejectedBeforeExecution, agent.lastIssue == nil,
               !agent.executor.pendingOutcome, agent.lineOutcomes.last == "dispatched",
               let value = ClipboardReceipt.capture(.general, after: copy.count, id: copy.goal) {
                switch value {
                case .object(let result): capturedClipboard = result
                case .text(let text, let count): copiedText = (text, count)
                }
            }
        }
        observationID = frame.observationID
        verifying = agent.verifyingResult
        if !agent.rejectedBeforeExecution {
            checkpoint.observed(pending: agent.executor.pendingOutcome, actions: agent.executor.confirmed)
        }
        output = ["status": "decide", "frame": UUID().uuidString.lowercased(),
                  "verifying": verifying, "little_change": agent.littleChange,
                  "browser": StreamAction.isBrowser(activePID.flatMap { NSRunningApplication(processIdentifier: $0)?.bundleIdentifier }),
                  "prepared": initialObservation == frame.observationID,
                  "jpeg": jpeg.base64EncodedString(), "context": context,
                  "rejected_before_execution": agent.rejectedBeforeExecution,
                  "system": DiveKit.Agent.systemPrompt()]
        output?["element_method"] = elementMethod
        elementMethod = nil
        if let metadata = capturedClipboard?.metadata(on: .general) {
            output?["clipboard_result"] = metadata
        }
        recordIssue(failed: false)
        if direct {
            output?["stream"] = vision.isSample(frame)
            let grid = frame.lumaGrid()
            // This pair can establish an outcome, never progress credit for a
            // rejected input. Only match observations on the same app/display.
            if let prior, verifying || (agent.rejectedBeforeExecution && agent.lastIssue == .frame_changed),
               prior.frame.displayID == frame.displayID, prior.frame.bounds == frame.bounds,
               prior.frame.frontPID == frame.frontPID, frame.capturedAt > prior.frame.capturedAt {
                output?["comparison_frame"] = prior.token
            }
            if let prior, !verifying, !agent.rejectedBeforeExecution,
               prior.frame.displayID == frame.displayID, prior.frame.bounds == frame.bounds,
               prior.frame.frontPID == frame.frontPID, frame.capturedAt > prior.frame.capturedAt {
                output?["previous_frame"] = prior.token
                output?["changes"] = vision.changes(since: prior.frame.capturedAt, until: frame, at: agent.executor.focus)
                if let grid, frameGate.last != nil {
                    output?["changed_rect"] = frameGate.feed(grid, width: 1000, height: 1000) ?? []
                }
            } else {
                frameGate.reset()
                if let grid { _ = frameGate.feed(grid, width: 1000, height: 1000) }
            }
            prior = nil
            controls = nil
            target = nil
        }
    }

    private func validateBatch(_ frame: Frame, _ lines: [String]) async -> DiveKit.Agent.BatchCheck {
        guard taskAuthorized, let approvedGoal else { return .deny(.authorization) }
        var binding: ElementBinding?
        if verifying {
            guard lines.count == 1, case .success(.done)? = CommandParser.parse(lines[0]) else { return .deny(.verification_only) }
        }
        func correctCommand(_ issue: DiveKit.Agent.Issue = .invalid_command) async -> DiveKit.Agent.BatchCheck {
            // Only an unexecuted, unbound command can be replanned. The agent
            // limits refreshes and rechecks the observation ticket after await.
            guard target == nil, pasteResult == nil, !submittingSearch else { return .deny(.invalid_command) }
            guard let current = try? await ScreenCapture.capture(display: frame.displayID) else {
                return .deny(.capture_failed)
            }
            if let reason = changed(current) { return .deny(reason) }
            return .refresh(current, issue)
        }
        var actions = 0
        var typing = false
        var application: AppLauncher.Target?
        for line in lines {
            guard case .success(let command)? = CommandParser.parse(line) else { return await correctCommand() }
            if command.touchesDesktop { actions += 1 }
            switch command {
            case .open(let name) where direct && lines.count == 1:
                guard let app = streamApplication ?? AppLauncher.Target(name, exactOnly: false) else {
                    return await correctCommand(.app_not_found)
                }
                // A final can use the bundle name after a spoken alias was already activated.
                if app.url == openedEarly, NSWorkspace.shared.frontmostApplication?.bundleURL == app.url {
                    return await correctCommand(.app_already_active)
                }
                application = app
            case .type: typing = true
            case .ignored: return await correctCommand()
            case .done:
                guard lines.count == 1 else { return .deny(.invalid_batch) }
            default: break
            }
        }
        guard actions <= 8, target == nil || (actions == 1 && lines.count == 1) else { return .deny(.invalid_batch) }
        func changed(_ observation: Frame) -> DiveKit.Agent.Issue? {
            guard taskAuthorized, approvedGoal == self.approvedGoal else { return .authorization }
            guard activeDisplay == ScreenCapture.displayUnderPointer() else { return .display_changed }
            guard observation.frontPID == activePID, activePID == NSWorkspace.shared.frontmostApplication?.processIdentifier
            else { return .foreground_changed }
            return nil
        }
        if let reason = changed(frame) { return .deny(reason) }
        let prepared = initialObservation == frame.observationID
        if actions > 0 || prepared {
            guard let current = try? await ScreenCapture.capture(display: frame.displayID),
                  let change = FrameDiff.change(frame, current, region: CGRect(x: 0, y: 0, width: 1000, height: 1000))
            else { return .deny(.capture_failed) }
            if let reason = changed(current) { return .deny(reason) }
            if change >= 3 { return .refresh(current, .frame_changed) }
            if let target {
                guard direct, let controls, case .success(let command)? = CommandParser.parse(lines[0])
                else { return .deny(.binding_changed) }
                let point: CGPoint?
                switch command {
                case .type: point = nil
                case .click(let x?, let y?, .left, 1): point = frame.point(x, y)
                default: return .deny(.invalid_batch)
                }
                binding = await controls.binding(target, at: point)
                if let reason = changed(current) { return .deny(reason) }
                guard self.controls === controls, self.target == target else { return .deny(.binding_changed) }
                if binding == nil { return .refresh(current, .binding_changed) }
            } else if direct, lines.count == 1, let pid = activePID,
                      case .success(.click(let x?, let y?, .left, 1))? = CommandParser.parse(lines[0]) {
                let hit = await ElementBinding.discover(at: frame.point(x, y), pid: pid)
                if let reason = changed(current) { return .deny(reason) }
                guard self.target == nil else { return .deny(.binding_changed) }
                switch hit {
                case .bound(let control): binding = control
                case .refresh: return .refresh(current, .target_changed)
                case .pointer: break
                }
            }
            if direct, typing || submittingSearch {
                let now = await VoiceFocus.read(pid: activePID)
                if let reason = changed(current) { return .deny(reason) }
                if now?.kind == "secure" { return .deny(.secure_input) }
                if focus?.element != now?.element || focus?.document != now?.document
                    || focus?.fullySelected != now?.fullySelected {
                    return .refresh(current, .focus_changed)
                }
                if submittingSearch {
                    guard let streamedSearch, now?.kind == "search", now?.element == streamedSearch.field,
                          AXNode(streamedSearch.field).value == streamedSearch.text else { return .deny(.search_changed) }
                    self.streamedSearch = nil
                }
            }
            if prepared {
                // A small control can move without changing the whole-screen average.
                for line in lines {
                    guard case .success(let command) = CommandParser.parse(line) else { return .deny(.invalid_command) }
                    switch command {
                    case let .click(x?, y?, _, _), let .scroll(x, y, _, _), let .move(x, y, _):
                        let target = FrameDiff.region(around: x, y, radius: 55)
                        guard let local = FrameDiff.change(frame, current, region: target) else { return .deny(.capture_failed) }
                        if local >= 3 { return .refresh(current, .target_changed) }
                    case .open, .wait: break
                    default:
                        // Text, keyboard, and completion depend on focus or small details anywhere.
                        if frame.jpeg != current.jpeg { return .refresh(current, .frame_changed) }
                    }
                }
            }
        }
        if pasteResult == nil, (capturedClipboard != nil || clipboardResult != nil), ClipboardReceipt.containsPaste(lines) {
            return .deny(.paste_changed)
        }
        if let pasteResult {
            guard lines == ["press cmd+v"], taskAuthorized, approvedGoal == self.approvedGoal else {
                return .deny(.paste_changed)
            }
            let pasteboard = NSPasteboard.general
            let count = pasteboard.changeCount
            if let textResult, pasteResult == textResult.id {
                guard let textCount = textResult.count, textCount == count,
                      focus?.kind == "text_area", let now = await VoiceFocus.read(pid: activePID),
                      focus?.element == now.element, taskAuthorized,
                      approvedGoal == self.approvedGoal, textCount == pasteboard.changeCount else {
                    return .deny(.paste_changed)
                }
            } else if let clipboardResult = capturedClipboard ?? clipboardResult, pasteResult == clipboardResult.id {
                guard clipboardResult.count == count, let currentFocus = focus,
                      ClipboardReceipt.acceptsFocus(kind: currentFocus.kind, role: currentFocus.role),
                      let now = await VoiceFocus.read(pid: activePID),
                      currentFocus.element == now.element, currentFocus.kind == now.kind, currentFocus.role == now.role,
                      taskAuthorized,
                      approvedGoal == self.approvedGoal, count == pasteboard.changeCount else {
                    return .deny(.paste_changed)
                }
                if let reason = changed(frame) { return .deny(reason) }
            } else {
                return .deny(.paste_changed)
            }
        }
        if collectingText, direct, let pid = activePID,
           binding?.isCopyMenuItem == true || ClipboardReceipt.endsWithCopy(lines) {
            textResult = nil
            clipboardResult = nil
            copiedText = nil
            capturedClipboard = nil
            copyStart = (NSPasteboard.general.changeCount, pid, approvedGoal)
        }
        if actions > 0 {
            captureAfter = ProcessInfo.processInfo.systemUptime
            checkpoint.dispatched()
        }
        if let binding {
            if binding.requestsFocus { requestedFocus = binding }
            return .bound(binding)
        }
        if let application { return .application(application) }
        return .allow
    }

    func phone(_ action: String, requestID: String?) async -> [String: Any] {
        if action == "review" {
            let end = ContinuousClock.now.advanced(by: .seconds(3))
            while prompt == nil, !ended, .now < end {
                do { try await Task.sleep(for: .milliseconds(150)) } catch { break }
            }
            guard authorized else { return ["status": "paused"] }
            guard let prompt else { return ["status": "waiting"] }
            // Older phones render the commands field. Give them the same task summary.
            return ["status": "review", "reviewID": prompt.id, "task": prompt.text, "commands": prompt.text]
        }
        guard authorized, let prompt, prompt.goal == goal, requestID == prompt.id,
              action == "approve" || action == "decline" else {
            return ["status": "expired"]
        }
        self.prompt = nil
        if action == "decline" {
            watchdog?.cancel()
            watchdog = nil
            resumable = false
            output = ["status": "stopped", "answer": "已取消这个任务。"]
            companion.hide()
            return ["status": "reviewed"]
        }
        approvedGoal = prompt.goal
        checkpoint.begin(prompt.text)
        agent.start(prompt.text)
        return ["status": "reviewed"]
    }

    private func startTask(_ text: String, id: String, initialFrame: Frame?) {
        if direct {
            approvedGoal = id
            checkpoint.begin(text)
            agent.start(text, initialFrame: initialFrame)
            return
        }
        // A legacy phone granted control on the understanding it would review each goal.
        approvedGoal = nil
        prompt = TaskReview(goal: id, text: text)
        companion.status("等待确认任务", working: true)
    }

    func exchange(_ request: [String: Any]) async -> [String: Any] {
        guard let id = request["goal"] as? String, UUID(uuidString: id) != nil,
              let kind = request["command"] as? String else { return ["status": "invalid"] }
        if kind == "cancel" || kind == "interrupt" {
            if goal == id {
                stop("已停止操作", interrupt: kind == "interrupt")
            }
            return ["status": "cancelled"]
        }
        guard authorized else { return output ?? ["status": "stopped"] }
        if kind == "result_text" {
            guard direct, let textResult, textResult.id == id else { return ["status": "stale"] }
            return ["status": "ok", "value": textResult.value, "can_paste": textResult.count == NSPasteboard.general.changeCount]
        }
        lastContact = .now
        if kind == "start" || kind == "resume" {
            let candidate = direct && observing && kind == "start" ? agent.currentFrame : nil
            let initialFrame = candidate.flatMap { frame in
                frame.observationID == request["observation"] as? String ? frame : nil
            }
            endObservation()
            guard let text = request["text"] as? String, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  !agent.running, observationID == nil, prompt == nil, approvedGoal == nil,
                  admitted.insert(id).inserted else { return ["status": "busy"] }
            let sameSession = resumable && agent.canResume && checkpoint.request != nil
            let saved = interruptedGoal
            if kind == "resume" && !sameSession && saved == nil { return ["status": "no_task"] }
            resumable = false
            goal = id
            currentStep = nil
            streamApplication = nil
            openedEarly = nil
            elementMethod = nil
            beginSource(text)
            pasteResult = nil
            prior = nil
            verifying = false
            initialObservation = initialFrame?.observationID
            output = nil
            watch()
            if kind == "resume" {
                approvedGoal = id
                if sameSession {
                    agent.resume()
                } else if let saved {
                    agent.start(saved + "\n" + checkpoint.summary)
                }
            } else {
                startTask(text, id: id, initialFrame: initialFrame)
            }
        } else {
            guard goal == id else { return ["status": "stale"] }
            switch kind {
            case "step":
                guard taskAuthorized, let token = request["frame"] as? String, token == output?["frame"] as? String,
                      let commands = request["text"] as? String, let observationID, let transport else {
                    return ["status": "stale"]
                }
                // A fresh frame grants observation rights only. A redelivered
                // step still belongs to the original OpenDive tool call.
                let stepID: String?
                if let supplied = request["step_id"] {
                    guard let value = supplied as? String, let uuid = UUID(uuidString: value)
                    else { return ["status": "stale"] }
                    stepID = uuid.uuidString.lowercased()
                    guard !admitted.contains("step:" + value.lowercased()) else {
                        return ["status": "stale", "reason": "outcome_unknown", "stage": "execution",
                                "step_id": value.lowercased(), "retryable": false]
                    }
                } else {
                    stepID = nil
                }
                submittingSearch = false
                streamApplication = nil
                if let method = request["stream_action"] as? String {
                    guard direct, request["paste_result"] == nil, !commands.contains(where: \.isNewline),
                          case .success(let command)? = CommandParser.parse(commands) else { return ["status": "stale"] }
                    let control = (request["element"] as? Int).flatMap { controls?.control($0) }
                    guard StreamAction.permits(method, command: command, control: control, focus: focus?.kind,
                                               selection: controls?.selection,
                                               searchMatches: streamedSearch != nil && streamedSearch?.field == focus?.element,
                                               frontBundle: activePID.flatMap { NSRunningApplication(processIdentifier: $0)?.bundleIdentifier })
                    else { return ["status": "requires_final"] }
                    if case .open(let name) = command {
                        guard let app = AppLauncher.Target(name, exactOnly: true) else {
                            return ["status": "requires_final"]
                        }
                        streamApplication = app
                    }
                    submittingSearch = method == "search"
                    if case .type(let text) = command, let focus, focus.kind == "search" {
                        streamedSearch = (focus.element, text)
                    } else if !submittingSearch {
                        streamedSearch = nil
                    }
                } else {
                    streamedSearch = nil
                }
                pasteResult = request["paste_result"] as? String
                if let reference = request["element"] {
                    guard direct, let number = reference as? Int, number > 0, controls?.token == token else {
                        return ["status": "stale"]
                    }
                    target = number
                }
                if direct, let frame = agent.currentFrame, frame.observationID == observationID {
                    prior = (token, frame)
                }
                output = nil
                self.observationID = nil
                currentStep = stepID
                if let stepID { admitted.insert("step:" + stepID) }
                transport.submit(commands, token: stepID ?? token, observation: observationID)
            case "steer":
                guard direct, taskAuthorized, agent.running, !agent.executor.pendingOutcome,
                      let text = request["text"] as? String, !text.isEmpty else { return ["status": "busy"] }
                beginSource(text)
                requestedFocus = nil
                pasteResult = nil
                prior = nil
                controls = nil
                target = nil
                observationID = nil
                output = nil
                currentStep = nil
                streamApplication = nil
                checkpoint.correct(text)
                agent.steer(text)
            case "poll": break
            default: return ["status": "invalid"]
            }
        }
        let end = ContinuousClock.now.advanced(by: .milliseconds(1400))
        while output == nil, prompt == nil, .now < end, goal == id {
            do { try await Task.sleep(for: .milliseconds(40)) } catch { break }
        }
        guard goal == id else { return ["status": "stale"] }
        if direct, let token = output?["frame"] as? String, output?["focus"] == nil {
            guard let pidAtCapture = activePID, agent.currentFrame?.frontPID == pidAtCapture,
                  NSWorkspace.shared.frontmostApplication?.processIdentifier == pidAtCapture
            else { return ["status": "stale"] }
            async let focusRead = VoiceFocus.read(pid: pidAtCapture)
            if !verifying, let frame = agent.currentFrame,
               NSRunningApplication(processIdentifier: pidAtCapture)?.bundleIdentifier != "com.apple.Chess" {
                let table = await FreefallCore.Observation.read(pid: pidAtCapture, token: token,
                                                               bounds: frame.bounds, request: sourceRequest)
                guard token == output?["frame"] as? String, pidAtCapture == NSWorkspace.shared.frontmostApplication?.processIdentifier
                else { return ["status": "stale"] }
                controls = table
                if let table, let entries = try? JSONSerialization.jsonObject(with: table.wire) {
                    if let selection = table.selection { output?["has_selection"] = selection.length > 0 }
                    output?["ax"] = ["table": token, "frame_seq": 0, "frame": [1000, 1000],
                                     "elements": entries, "truncated": table.truncated,
                                     "fields_complete": table.fieldsComplete, "focused": table.focused ?? 0]
                }
            }
            let snapshot = await focusRead
            if let pid = activePID, let frame = agent.currentFrame,
               let bundle = NSRunningApplication(processIdentifier: pid)?.bundleIdentifier,
               bundle == "com.apple.Chess" || bundle == "com.tencent.WeWorkMac" {
                let targets = await VoiceTargets.read(pid: pid, frame: frame, bundle: bundle)
                guard token == output?["frame"] as? String, pid == NSWorkspace.shared.frontmostApplication?.processIdentifier
                else { return ["status": "stale"] }
                output?["targets"] = targets
            }
            guard taskAuthorized, goal == id, token == output?["frame"] as? String,
                  pidAtCapture == NSWorkspace.shared.frontmostApplication?.processIdentifier else { return ["status": "stale"] }
            focus = snapshot
            if output?["has_selection"] as? Bool == true {
                output?["fully_selected"] = snapshot?.fullySelected == true
            }
            if let document = snapshot?.document {
                if documentTokens[document] == nil {
                    documentTokens[document] = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
                }
                output?["edit_target"] = documentTokens[document]
            }
            if let requestedFocus {
                output?["focus_matched"] = snapshot.map { requestedFocus.matchesFocus($0.element) } ?? false
                self.requestedFocus = nil
            }
            output?["focus"] = snapshot?.kind ?? "unknown"
        }
        return output ?? ["status": prompt == nil ? "working" : "review"]
    }
}
