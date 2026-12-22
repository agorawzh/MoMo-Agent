import AppKit
import Foundation
import Darwin
import MoMoAgentClient

enum DesktopModelLoginFlow: String { case device, browser }

struct DesktopModelLogin: Identifiable {
    let id = UUID()
    let provider: DesktopModelProvider
    let flow: DesktopModelLoginFlow
    let force: Bool
    let applyAfterLogin: Bool
    var authorizationURL: URL?
    var code: String?
    var expiresAt = Date.now.addingTimeInterval(300)
    var failure: String?

    init(
        provider: DesktopModelProvider,
        flow: DesktopModelLoginFlow,
        force: Bool = false,
        applyAfterLogin: Bool = false
    ) {
        self.provider = provider
        self.flow = flow
        self.force = force
        self.applyAfterLogin = applyAfterLogin
    }
}

private struct ModelAuthorization: Decodable {
    let event: String
    let url: URL
    let code: String?
    let expiresAt: Double

    func accepts(_ provider: DesktopModelProvider) -> Bool {
        guard let host = url.host, url.scheme == "https", url.user == nil, url.password == nil,
              url.absoluteString.count <= 16_384, (code?.count ?? 0) <= 64,
              url.port == nil || url.port == 443 else { return false }
        switch provider {
        case .codex: return host == "auth.openai.com" && ["/codex/device", "/oauth/authorize"].contains(url.path)
        case .claude: return ["claude.ai", "console.anthropic.com", "platform.claude.com"].contains(host)
                && url.path == "/oauth/authorize"
        case .agy:
            return host == "accounts.google.com" && ["/o/oauth2/auth", "/o/oauth2/v2/auth"].contains(url.path)
        case .api: return false
        }
    }
}

private nonisolated func stopModelProcess(_ process: Process) {
    guard process.isRunning else { return }
    process.terminate()
    Task.detached {
        try? await Task.sleep(for: .seconds(2))
        if process.isRunning { kill(process.processIdentifier, SIGKILL) }
    }
}

enum DesktopModelProvider: String, CaseIterable, Identifiable, Sendable {
    case codex, claude, agy, api
    var id: String { rawValue }
    var label: String {
        switch self {
        case .codex: String(localized: "Codex 订阅")
        case .claude: String(localized: "Claude 订阅")
        case .agy: String(localized: "Antigravity (Gemini 订阅)")
        case .api: "API"
        }
    }
    var name: String {
        switch self {
        case .codex: "Codex"
        case .claude: "Claude"
        case .agy: "Antigravity"
        case .api: "API"
        }
    }
    var detail: String {
        switch self {
        case .codex: String(localized: "登录 ChatGPT 账号，让 MoMo 使用你的 Codex 订阅。")
        case .claude: String(localized: "通过 Claude Code 登录，让 MoMo 使用你的 Claude 订阅。")
        case .agy: String(localized: "通过 Antigravity CLI 登录 Google 账号，使用 Gemini 订阅运行 MoMo。")
        case .api: String(localized: "填写兼容 OpenAI 的 API 地址、模型和密钥。")
        }
    }

    init(configProvider raw: String?) {
        let normalized = (raw ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        switch normalized {
        case "openai-codex", "codex": self = .codex
        case "anthropic", "claude": self = .claude
        case "agy", "antigravity": self = .agy
        default: self = .api
        }
    }

    func matches(noticeProvider: String) -> Bool {
        let normalized = noticeProvider.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        switch self {
        case .codex: return normalized == "openai-codex" || normalized == "codex"
        case .claude: return normalized == "anthropic" || normalized == "claude"
        case .agy: return normalized == "agy" || normalized == "antigravity"
        case .api: return normalized == "custom" || normalized == "api"
        }
    }

    static func subscriptionProvider(forNotice noticeProvider: String) -> DesktopModelProvider? {
        allCases.first { $0 != .api && $0.matches(noticeProvider: noticeProvider) }
    }
}

struct DesktopSavedModelSelection: Equatable, Sendable {
    let provider: DesktopModelProvider
    let modelName: String
    let baseURL: String
}

struct DesktopModelAccount: Decodable, Sendable {
    let provider: DesktopModelProvider
    let connected: Bool
    let models: [String]
    let loginAvailable: Bool
    let quota: ModelQuotaSnapshot?
    var clearedNoticeID: String? = nil
}

extension DesktopModelProvider: Decodable {}

extension ProviderServiceNotice {
    var isAuthIssue: Bool { kind == "auth" }
}

extension DesktopModel {
    var subscriptionConnected: Bool { modelAccount?.provider == modelProvider && modelAccount?.connected == true }
    var subscriptionNeedsReauth: Bool {
        guard let notice = taskStore?.providerNotice,
              reauthenticatedNoticeID != notice.id,
              subscriptionReloginTarget(for: notice) == modelProvider
        else { return false }
        return true
    }

    func subscriptionReloginTarget(for notice: ProviderServiceNotice) -> DesktopModelProvider? {
        guard notice.isAuthIssue else { return nil }
        if let provider = DesktopModelProvider.subscriptionProvider(forNotice: notice.provider) {
            return provider
        }
        guard notice.provider == "unknown", let active = activeModelProvider, active != .api else { return nil }
        return active
    }

    func refreshModelAccount(force: Bool = false) async {
        guard isPrepared, modelProvider != .api, busy == nil, modelLogin == nil else { return }
        if let task = modelAccountRefreshTask { await task.value; return }
        if !force, modelAccount?.provider == modelProvider,
           let checked = modelAccountCheckedAt, Date.now.timeIntervalSince(checked) < 300 { return }
        let provider = modelProvider
        let refreshID = UUID()
        modelAccountRefreshID = refreshID
        modelConnectionCancelled = false
        loadingModelAccount = true
        // The model owns the refresh: closing/reopening Settings must not restart the subprocess.
        let task = Task { [weak self] in
            guard let self else { return }
            defer {
                if modelAccountRefreshID == refreshID {
                    loadingModelAccount = false; modelAccountRefreshTask = nil; modelAccountRefreshID = nil
                }
            }
            do {
                let account = try await modelCommand("status", provider: provider)
                guard provider == modelProvider, modelAccountRefreshID == refreshID else { return }
                applyModelAccount(account, updateSelection: false)
            } catch is CancellationError { }
            catch {
                if provider == modelProvider, modelAccountRefreshID == refreshID, !modelConnectionCancelled {
                    failure = error.localizedDescription
                }
            }
        }
        modelAccountRefreshTask = task
        await task.value
    }

    func beginModelLogin(
        flow: DesktopModelLoginFlow = .device,
        force: Bool = false,
        applyAfterLogin: Bool = false
    ) {
        guard busy == nil, modelProvider != .api else { return }
        cancelModelConnection()
        modelConnectionCancelled = false
        failure = nil
        let login = DesktopModelLogin(
            provider: modelProvider,
            flow: flow,
            force: force,
            applyAfterLogin: applyAfterLogin
        )
        modelLogin = login
        modelLoginTask = Task {
            defer { if modelLogin?.id == login.id { modelLoginTask = nil } }
            do {
                var account: DesktopModelAccount
                var ranInteractiveLogin = false
                if login.force {
                    ranInteractiveLogin = true
                    account = try await modelCommand("login", provider: login.provider, timeout: max(0.1, login.expiresAt.timeIntervalSinceNow))
                } else {
                    account = try await modelCommand("status", provider: login.provider)
                    guard modelLogin?.id == login.id else { return }
                    if !account.connected {
                        ranInteractiveLogin = true
                        account = try await modelCommand("login", provider: login.provider, timeout: max(0.1, login.expiresAt.timeIntervalSinceNow))
                    }
                }
                guard modelLogin?.id == login.id, !Task.isCancelled else { return }
                applyModelAccount(account, updateSelection: !login.force)
                if account.connected {
                    if ranInteractiveLogin {
                        reauthenticatedNoticeID = taskStore?.providerNotice?.id
                    }
                    modelLoginTask = nil
                    modelLogin = nil
                    if login.applyAfterLogin, !modelName.isEmpty {
                        await startAgent()
                    } else if login.provider == activeModelProvider, account.quota == nil {
                        Task { [weak self] in await self?.refreshModelQuota(force: true) }
                    }
                } else {
                    modelLogin?.failure = String(localized: "登录尚未完成，请重试。")
                }
            } catch is CancellationError { }
            catch { if modelLogin?.id == login.id { modelLogin?.failure = error.localizedDescription } }
        }
    }

    func connectModel(continueSetup: Bool) async {
        guard busy == nil, !loadingModelAccount, modelLogin == nil else { return }
        if modelProvider != .api, !subscriptionConnected || subscriptionNeedsReauth {
            beginModelLogin(force: subscriptionNeedsReauth, applyAfterLogin: !continueSetup && !modelName.isEmpty)
        } else if continueSetup { await startAndContinue() }
        else { await startAgent() }
    }

    func cancelModelConnection() {
        modelConnectionCancelled = true
        modelAccountRefreshID = nil
        modelAccountRefreshTask?.cancel(); modelAccountRefreshTask = nil
        modelLoginTask?.cancel(); modelLoginTask = nil
        modelLogin = nil
        loadingModelAccount = false
        if let process = modelProcess { stopModelProcess(process) }
        modelProcess = nil
    }

    func applyModelAccount(_ account: DesktopModelAccount, updateSelection: Bool = true) {
        modelAccount = account
        if account.provider == activeModelProvider {
            if let quota = account.quota {
                modelQuota = quota
                modelQuotaError = nil
                modelQuotaCheckedAt = .now
            }
            if account.provider != .codex || !account.connected {
                lifeIllustrations.invalidateSupport()
            } else {
                Task { [weak self] in await self?.lifeIllustrations.refresh() }
            }
        }
        modelAccountCheckedAt = .now
        if modelName.isEmpty || updateSelection && !account.models.contains(modelName) {
            modelName = account.models.first ?? ""
        }
    }

    func cancelModelQuotaRefresh() {
        modelQuotaRefreshID = nil
        modelQuotaRefreshTask?.cancel()
        modelQuotaRefreshTask = nil
        loadingModelQuota = false
    }

    /// Loads the committed active model provider's quota/balance snapshot.
    /// Always anchored to `activeModel` (never unsaved Settings draft edits), using the
    /// local Mac gateway when online and falling back to `model_setup.py quota` when offline.
    func refreshModelQuota(force: Bool = false) async {
        guard isPrepared, busy == nil, let active = activeModel else { return }
        if !force, let existing = modelQuotaRefreshTask {
            await existing.value
            return
        }
        if !force, let checked = modelQuotaCheckedAt, Date.now.timeIntervalSince(checked) < 60, modelQuota != nil {
            return
        }
        if force {
            cancelModelQuotaRefresh()
        }
        let refreshID = UUID()
        modelQuotaRefreshID = refreshID
        loadingModelQuota = true
        modelQuotaError = nil

        let task = Task { [weak self] in
            guard let self else { return }
            defer {
                if modelQuotaRefreshID == refreshID {
                    loadingModelQuota = false
                    modelQuotaRefreshTask = nil
                    modelQuotaRefreshID = nil
                }
            }
            do {
                let snapshot: ModelQuotaSnapshot
                if let store = taskStore, status?.agentOnline == true || isAgentOnline {
                    do {
                        snapshot = try await store.fetchModelQuota(refresh: force)
                    } catch {
                        if error is CancellationError { throw error }
                        snapshot = try await modelQuotaCommand(for: active)
                    }
                } else {
                    snapshot = try await modelQuotaCommand(for: active)
                }
                guard activeModel == active, modelQuotaRefreshID == refreshID else { return }
                modelQuota = snapshot
                modelQuotaError = nil
                modelQuotaCheckedAt = .now
            } catch is CancellationError {
            } catch {
                if activeModel == active, modelQuotaRefreshID == refreshID {
                    modelQuotaError = error.localizedDescription
                }
            }
        }
        modelQuotaRefreshTask = task
        await task.value
    }

    private func modelQuotaCommand(for selection: DesktopSavedModelSelection) async throws -> ModelQuotaSnapshot {
        try Task.checkCancellation()
        let process = Process()
        process.executableURL = runtimePython
        let isolation = hasBundledRuntime ? ["-I", "-B"] : []
        var arguments = isolation + [
            "-X", "pycache_prefix=" + dataDirectory.appendingPathComponent("runtime/bytecode").path,
            repository.appendingPathComponent("Apps/MacApp/Runtime/model_setup.py").path,
            "quota", "--provider", selection.provider.rawValue, "--data-dir", dataDirectory.path
        ]
        let trimmedModel = selection.modelName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedModel.isEmpty {
            arguments += ["--model", trimmedModel]
        }
        process.arguments = arguments
        process.environment = ProcessInfo.processInfo.environment.filter {
            ["PATH", "HOME", "USER", "LANG", "TMPDIR", "SHELL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
             "http_proxy", "https_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE"].contains($0.key)
        }
        process.environment?["PATH"] = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin").path + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        process.currentDirectoryURL = repository
        let output = Pipe()
        process.standardOutput = output
        process.standardInput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        try process.run()
        defer { try? output.fileHandleForReading.close() }
        let clock = ContinuousClock()
        let duration: TimeInterval = 20
        let deadline = clock.now.advanced(by: .seconds(duration))
        let watchdog = Task.detached {
            do { try await Task.sleep(for: .seconds(duration)) } catch { return }
            stopModelProcess(process)
        }
        defer { watchdog.cancel() }
        let (data, code) = await withTaskCancellationHandler {
            await Task.detached {
                var buffer = Data()
                while true {
                    let chunk = output.fileHandleForReading.availableData
                    if chunk.isEmpty { break }
                    buffer.append(chunk)
                    if buffer.count > 262_144 { stopModelProcess(process); break }
                }
                process.waitUntilExit()
                return (buffer, process.terminationStatus)
            }.value
        } onCancel: { stopModelProcess(process) }
        try Task.checkCancellation()
        guard clock.now < deadline else {
            throw DesktopError.message(String(localized: "获取额度超时，请稍后重试。"))
        }
        let lines = data.split(separator: 10)
        let payload = lines.last.map { Data($0) } ?? data
        guard code == 0 else {
            struct Failure: Decodable { let error: String }
            let detail = try? JSONDecoder().decode(Failure.self, from: payload)
            throw DesktopError.message(detail?.error ?? String(localized: "暂时无法获取额度信息，请稍后重试。"))
        }
        guard let snapshot = try? JSONDecoder().decode(ModelQuotaSnapshot.self, from: payload) else {
            throw DesktopError.message(String(localized: "额度响应格式异常，请稍后重试。"))
        }
        return snapshot
    }

    func modelCommand(_ command: String, provider: DesktopModelProvider, timeout: TimeInterval? = nil, verifiedEndpoint: (url: URL, started: Date)? = nil) async throws -> DesktopModelAccount {
        try Task.checkCancellation()
        let loginID = modelLogin?.id
        let process = Process()
        process.executableURL = runtimePython
        let isolation = hasBundledRuntime ? ["-I", "-B"] : []
        process.arguments = isolation + ["-X", "pycache_prefix=" + dataDirectory.appendingPathComponent("runtime/bytecode").path,
                             repository.appendingPathComponent("Apps/MacApp/Runtime/model_setup.py").path,
                             command, "--provider", provider.rawValue, "--data-dir", dataDirectory.path]
        if let verifiedEndpoint {
            process.arguments? += ["--base-url", verifiedEndpoint.url.absoluteString,
                                   "--probe-started", String(verifiedEndpoint.started.timeIntervalSince1970)]
        }
        if command == "verify" { process.arguments? += ["--model", modelName] }
        if command == "login", let flow = modelLogin?.flow { process.arguments? += ["--flow", flow.rawValue] }
        process.environment = ProcessInfo.processInfo.environment.filter {
            ["PATH", "HOME", "USER", "LANG", "TMPDIR", "SHELL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
             "http_proxy", "https_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE"].contains($0.key)
        }
        process.environment?["PATH"] = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin").path + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        process.currentDirectoryURL = repository
        let output = Pipe()
        process.standardOutput = output
        process.standardInput = FileHandle.nullDevice
        let log = dataDirectory.appendingPathComponent("runtime/model-setup.log")
        try FileManager.default.createDirectory(at: log.deletingLastPathComponent(), withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: log.path, contents: nil, attributes: [.posixPermissions: 0o600])
        let handle = try FileHandle(forWritingTo: log)
        process.standardError = handle
        try process.run()
        modelProcess = process
        defer {
            if modelProcess === process { modelProcess = nil }
            try? handle.close(); try? output.fileHandleForReading.close()
        }
        let clock = ContinuousClock()
        let duration = timeout ?? (command == "login" ? 305 : 60)
        let deadline = clock.now.advanced(by: .seconds(duration))
        let watchdog = Task.detached {
            do { try await Task.sleep(for: .seconds(duration)) } catch { return }
            stopModelProcess(process)
        }
        defer { watchdog.cancel() }
        let (data, code) = await withTaskCancellationHandler {
            await Task.detached {
                var buffer = Data(), result = Data()
                while true {
                    let chunk = output.fileHandleForReading.availableData
                    if chunk.isEmpty { break }
                    buffer.append(chunk)
                    if buffer.count > 1_048_576 { stopModelProcess(process); break }
                    while let end = buffer.firstIndex(of: 10) {
                        let line = Data(buffer[..<end]); buffer.removeSubrange(...end)
                        if let auth = try? JSONDecoder().decode(ModelAuthorization.self, from: line),
                           auth.event == "authorization", auth.accepts(provider) {
                            await MainActor.run {
                                guard command == "login", let loginID, var login = self.modelLogin,
                                      login.id == loginID else { return }
                                login.authorizationURL = auth.url
                                login.code = auth.code
                                login.expiresAt = min(login.expiresAt, Date(timeIntervalSince1970: auth.expiresAt))
                                self.modelLogin = login
                            }
                        } else { result = line }
                    }
                }
                process.waitUntilExit()
                return (buffer.isEmpty ? result : buffer, process.terminationStatus)
            }.value
        } onCancel: { stopModelProcess(process) }
        try Task.checkCancellation()
        guard modelProcess === process else { throw CancellationError() }
        guard clock.now < deadline else { throw DesktopError.message(command == "login" ? String(localized: "登录已超时，请重试。") : String(localized: "连接超时，请重试。")) }
        guard code == 0 else {
            struct Failure: Decodable { let error: String }
            let detail = try? JSONDecoder().decode(Failure.self, from: data)
            throw DesktopError.message(detail?.error ?? String(localized: "模型连接没有完成，请重试。"))
        }
        guard let account = try? JSONDecoder().decode(DesktopModelAccount.self, from: data) else {
            throw DesktopError.message(String(localized: "模型连接没有完成，请重试。"))
        }
        return account
    }

    private func macDiagnosticsPayload(note: String) -> DiagnosticsUploadPayload {
        let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String
        let appBuild = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String
        var diag: [String: String] = [
            "macos_version": ProcessInfo.processInfo.operatingSystemVersionString,
            "agent_online": String(status?.agentOnline == true),
            "tunnel_mode": status?.tunnel.mode ?? "unknown",
            "tunnel_state": status?.tunnel.state ?? "unknown",
            "tailnet_state": tailnet.state,
            "paired_devices": String(status?.devices.filter { $0.state == "approved" }.count ?? 0),
        ]
        if let store = taskStore {
            for (key, value) in store.outboxDiagnosticsSummary() {
                diag[key] = value
            }
        }
        return DiagnosticsUploadPayload(
            note: note,
            platform: "macOS",
            clientVersion: appVersion,
            clientBuild: appBuild,
            clientDiagnostics: diag
        )
    }

    /// Uploads a redacted diagnostics `.zip` bundle via the live local gateway, falling back
    /// to invoking `momo_agent.py diagnostics --upload` directly when the daemon is offline.
    func uploadDiagnostics(note: String) async throws -> DiagnosticsUploadResult {
        let payload = macDiagnosticsPayload(note: note)
        if let store = taskStore, status?.agentOnline == true || isAgentOnline {
            do {
                return try await store.uploadDiagnostics(payload)
            } catch {
                if error is CancellationError { throw error }
                if case AgentClientError.http(let code, _, let message, _) = error,
                   (400..<500).contains(code) || code == 502 || code == 503,
                   let message, !message.isEmpty {
                    throw DesktopError.message(message)
                }
            }
        }
        let data = try await runDiagnosticsSubprocess(upload: true, note: note)
        guard let result = try? JSONDecoder().decode(DiagnosticsUploadResult.self, from: data) else {
            throw DesktopError.message(String(localized: "诊断上传响应格式异常，请稍后重试。"))
        }
        return result
    }

    /// Exports a redacted diagnostics `.zip` locally and reveals it in Finder.
    func exportDiagnostics(note: String) async throws -> DiagnosticsExportResult {
        let payload = macDiagnosticsPayload(note: note)
        let result: DiagnosticsExportResult
        if let store = taskStore, status?.agentOnline == true || isAgentOnline {
            do {
                result = try await store.exportDiagnostics(payload)
            } catch {
                if error is CancellationError { throw error }
                let data = try await runDiagnosticsSubprocess(upload: false, note: note)
                guard let decoded = try? JSONDecoder().decode(DiagnosticsExportResult.self, from: data) else {
                    throw DesktopError.message(String(localized: "导出诊断日志失败，请稍后重试。"))
                }
                result = decoded
            }
        } else {
            let data = try await runDiagnosticsSubprocess(upload: false, note: note)
            guard let decoded = try? JSONDecoder().decode(DiagnosticsExportResult.self, from: data) else {
                throw DesktopError.message(String(localized: "导出诊断日志失败，请稍后重试。"))
            }
            result = decoded
        }
        let url = URL(fileURLWithPath: result.path)
        if FileManager.default.fileExists(atPath: url.path) {
            NSWorkspace.shared.activateFileViewerSelecting([url])
        }
        return result
    }

    private func runDiagnosticsSubprocess(upload: Bool, note: String) async throws -> Data {
        try Task.checkCancellation()
        guard FileManager.default.isExecutableFile(atPath: runtimePython.path) else {
            throw DesktopError.message(String(localized: "运行环境尚未就绪，请先准备运行环境。"))
        }
        let process = Process()
        process.executableURL = runtimePython
        let isolation = hasBundledRuntime ? ["-I", "-B"] : []
        var arguments = isolation + [
            "-X", "pycache_prefix=" + dataDirectory.appendingPathComponent("runtime/bytecode").path,
            repository.appendingPathComponent("Apps/MacApp/Runtime/momo_agent.py").path,
            "diagnostics", "--data-dir", dataDirectory.path, "--platform", "macOS",
        ]
        if upload {
            arguments.append("--upload")
        }
        let trimmedNote = note.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedNote.isEmpty {
            arguments += ["--note", String(trimmedNote.prefix(280))]
        }
        process.arguments = arguments
        process.environment = ProcessInfo.processInfo.environment.filter {
            ["PATH", "HOME", "USER", "LANG", "TMPDIR", "SHELL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
             "http_proxy", "https_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
             "MOMO_DIAGNOSTICS_UPLOAD_URL"].contains($0.key)
        }
        if let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String, !appVersion.isEmpty {
            process.environment?["MOMO_APP_VERSION"] = appVersion
        }
        if let appBuild = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String, !appBuild.isEmpty {
            process.environment?["MOMO_APP_BUILD"] = appBuild
        }
        process.currentDirectoryURL = repository
        let stdout = Pipe()
        let stderr = Pipe()
        process.standardOutput = stdout
        process.standardError = stderr
        process.standardInput = FileHandle.nullDevice
        try process.run()
        defer {
            try? stdout.fileHandleForReading.close()
            try? stderr.fileHandleForReading.close()
        }
        let duration: TimeInterval = upload ? 45 : 25
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .seconds(duration))
        let watchdog = Task.detached {
            do { try await Task.sleep(for: .seconds(duration)) } catch { return }
            stopModelProcess(process)
        }
        defer { watchdog.cancel() }
        let (outData, errData, code) = await withTaskCancellationHandler {
            await Task.detached {
                async let outRead: Data = Task.detached {
                    var buf = Data()
                    while true {
                        let chunk = stdout.fileHandleForReading.availableData
                        if chunk.isEmpty { break }
                        buf.append(chunk)
                        if buf.count > 262_144 { stopModelProcess(process); break }
                    }
                    return buf
                }.value
                async let errRead: Data = Task.detached {
                    var buf = Data()
                    while true {
                        let chunk = stderr.fileHandleForReading.availableData
                        if chunk.isEmpty { break }
                        buf.append(chunk)
                        if buf.count > 65_536 { break }
                    }
                    return buf
                }.value
                let out = await outRead
                let err = await errRead
                process.waitUntilExit()
                return (out, err, process.terminationStatus)
            }.value
        } onCancel: { stopModelProcess(process) }
        try Task.checkCancellation()
        guard clock.now < deadline else {
            throw DesktopError.message(upload ? String(localized: "上传诊断日志超时，请检查网络或先导出本地 ZIP。") : String(localized: "导出诊断日志超时，请重试。"))
        }
        guard code == 0 else {
            let errText = String(data: errData, encoding: .utf8)?
                .replacingOccurrences(of: "MoMo runtime: ", with: "")
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            throw DesktopError.message(errText.isEmpty ? String(localized: "操作未完成，请稍后重试。") : errText)
        }
        return outData
    }
}
