import SwiftUI
import MoMoAgentClient

enum ModelQuotaDisplayMode: String {
    case used
    case remaining

    static let storageKey = "momo.modelQuota.displayMode"

    var showingRemaining: Bool { self == .remaining }
    var toggleLabel: String { self == .remaining ? "剩余" : "已用" }
    var next: ModelQuotaDisplayMode { self == .used ? .remaining : .used }
    var toggleHelpText: String {
        self == .used ? "切换为显示剩余百分比" : "切换为显示已用百分比"
    }
}

enum ModelQuotaStyle {
    static func healthyColor(for colorScheme: ColorScheme) -> Color {
        colorScheme == .dark
            ? Color(.sRGB, red: 0.06, green: 0.73, blue: 0.51, opacity: 1.0)
            : Color(.sRGB, red: 0.02, green: 0.59, blue: 0.41, opacity: 1.0)
    }

    static func warningColor(for colorScheme: ColorScheme) -> Color {
        colorScheme == .dark
            ? Color(.sRGB, red: 0.92, green: 0.70, blue: 0.03, opacity: 1.0)
            : Color(.sRGB, red: 0.85, green: 0.53, blue: 0.02, opacity: 1.0)
    }

    static var urgentColor: Color { MoMoPalette.failure }

    static func barColor(usedPercent: Int, remainingPercent: Int, colorScheme: ColorScheme) -> Color {
        if usedPercent >= 90 || remainingPercent == 0 {
            return urgentColor
        }
        if usedPercent >= 80 {
            return warningColor(for: colorScheme)
        }
        return healthyColor(for: colorScheme)
    }

    static func ringColor(maxUsedPercent: Int, exhausted: Bool, colorScheme: ColorScheme) -> Color {
        if exhausted || maxUsedPercent >= 90 {
            return urgentColor
        }
        if maxUsedPercent >= 80 {
            return warningColor(for: colorScheme)
        }
        return MoMoPalette.ink.opacity(colorScheme == .dark ? 0.54 : 0.48)
    }
}

/// Shared provider quota & balance display used in both Mac Settings and iPhone Settings.
struct ModelQuotaCardView: View {
    let snapshot: ModelQuotaSnapshot?
    let loading: Bool
    let errorMessage: String?
    let onRefresh: () -> Void
    @AppStorage(ModelQuotaDisplayMode.storageKey) private var displayModeRaw = ModelQuotaDisplayMode.used.rawValue

    init(
        snapshot: ModelQuotaSnapshot?,
        loading: Bool,
        errorMessage: String? = nil,
        onRefresh: @escaping () -> Void
    ) {
        self.snapshot = snapshot
        self.loading = loading
        self.errorMessage = errorMessage
        self.onRefresh = onRefresh
    }

    private var displayMode: ModelQuotaDisplayMode {
        ModelQuotaDisplayMode(rawValue: displayModeRaw) ?? .used
    }

    private var isRefreshingExisting: Bool {
        loading && snapshot != nil
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            headerRow
            ModelQuotaContentBody(
                snapshot: snapshot,
                loading: loading,
                errorMessage: errorMessage,
                displayMode: displayMode,
                onRefresh: onRefresh
            )
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("model.quota.card")
    }

    private var headerRow: some View {
        HStack(alignment: .center, spacing: 8) {
            if let snapshot, !snapshot.displayProviderLabel.isEmpty {
                Text(verbatim: snapshot.displayProviderLabel)
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(.primary)
                if !snapshot.planType.isEmpty {
                    Text(verbatim: snapshot.planType)
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(Capsule().fill(MoMoPalette.hoverFill))
                }
            } else {
                Text("模型额度")
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(.primary)
            }

            Spacer(minLength: 8)

            if let snapshot, !snapshot.buckets.isEmpty {
                ModelQuotaModeToggleButton(mode: displayMode) {
                    displayModeRaw = displayMode.next.rawValue
                }
            }

            if !isRefreshingExisting, let date = snapshot?.fetchedDate, snapshot?.status == "ok" {
                Text("更新于 \(date, format: .dateTime.hour().minute())")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
            }

            ModelQuotaRefreshButton(
                loading: loading,
                showSpinner: isRefreshingExisting,
                onRefresh: onRefresh
            )
        }
    }
}

/// Compact popover card presented from the Mac sidebar rail mini ring.
struct ModelQuotaPopoverContent: View {
    let snapshot: ModelQuotaSnapshot?
    let loading: Bool
    let errorMessage: String?
    let onRefresh: () -> Void
    let onOpenModelSettings: () -> Void
    @AppStorage(ModelQuotaDisplayMode.storageKey) private var displayModeRaw = ModelQuotaDisplayMode.used.rawValue

    init(
        snapshot: ModelQuotaSnapshot?,
        loading: Bool,
        errorMessage: String? = nil,
        onRefresh: @escaping () -> Void,
        onOpenModelSettings: @escaping () -> Void
    ) {
        self.snapshot = snapshot
        self.loading = loading
        self.errorMessage = errorMessage
        self.onRefresh = onRefresh
        self.onOpenModelSettings = onOpenModelSettings
    }

    private var displayMode: ModelQuotaDisplayMode {
        ModelQuotaDisplayMode(rawValue: displayModeRaw) ?? .used
    }

    private var isInitialLoading: Bool {
        loading && snapshot == nil
    }

    private var isRefreshingExisting: Bool {
        loading && snapshot != nil
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .center, spacing: 6) {
                if let snapshot, !snapshot.displayProviderLabel.isEmpty {
                    Text(verbatim: snapshot.displayProviderLabel)
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(.primary)
                        .lineLimit(1)
                    if !snapshot.planType.isEmpty {
                        Text(verbatim: snapshot.planType)
                            .font(.system(size: 10.5, weight: .medium))
                            .foregroundStyle(.secondary)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(Capsule().fill(MoMoPalette.hoverFill))
                            .lineLimit(1)
                    }
                } else {
                    Text("模型额度")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(.primary)
                }

                Spacer(minLength: 6)

                if let snapshot, !snapshot.buckets.isEmpty {
                    ModelQuotaModeToggleButton(mode: displayMode) {
                        displayModeRaw = displayMode.next.rawValue
                    }
                }
            }

            HStack(alignment: .center, spacing: 6) {
                subtitleText
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
                Spacer(minLength: 8)
                ModelQuotaRefreshButton(
                    loading: loading,
                    showSpinner: isRefreshingExisting,
                    onRefresh: onRefresh
                )
            }

            Rectangle()
                .fill(MoMoPalette.borderSubtle)
                .frame(height: 0.5)
                .accessibilityHidden(true)

            ModelQuotaContentBody(
                snapshot: snapshot,
                loading: loading,
                errorMessage: errorMessage,
                displayMode: displayMode,
                onRefresh: onRefresh
            )
            .padding(.vertical, 2)

            Rectangle()
                .fill(MoMoPalette.borderSubtle)
                .frame(height: 0.5)
                .accessibilityHidden(true)

            HStack(alignment: .center, spacing: 8) {
                Text("自动缓存 · 只读查询")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                Spacer(minLength: 8)
                Button(action: onOpenModelSettings) {
                    HStack(spacing: 3) {
                        Text("模型设置")
                        Image(systemName: "arrow.right")
                            .font(.system(size: 10, weight: .medium))
                    }
                    .font(.system(size: 11.5, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("model.quota.openSettings")
            }
        }
        .padding(14)
        .frame(width: 288)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("model.quota.popover")
    }

    @ViewBuilder
    private var subtitleText: some View {
        if isInitialLoading {
            Text("正在获取额度")
        } else if isRefreshingExisting {
            Text("正在刷新…")
        } else if let date = snapshot?.fetchedDate, snapshot?.status == "ok" {
            Text("更新于 \(date, format: .dateTime.hour().minute())")
        } else {
            Text("当前模型额度")
        }
    }
}

private struct ModelQuotaModeToggleButton: View {
    let mode: ModelQuotaDisplayMode
    let onToggle: () -> Void

    init(mode: ModelQuotaDisplayMode, onToggle: @escaping () -> Void) {
        self.mode = mode
        self.onToggle = onToggle
    }

    var body: some View {
        Button(action: onToggle) {
            HStack(spacing: 3) {
                Text(mode.toggleLabel)
                Image(systemName: "arrow.up.arrow.down")
                    .font(.system(size: 9.5, weight: .medium))
            }
            .font(.system(size: 11, weight: .medium))
            .foregroundStyle(.secondary)
            .padding(.horizontal, 7)
            .padding(.vertical, 3)
            .background(
                RoundedRectangle(cornerRadius: 6, style: .continuous)
                    .fill(MoMoPalette.hoverFill)
            )
            .contentShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
        }
        .buttonStyle(.plain)
        #if os(macOS)
        .help(mode.toggleHelpText)
        #endif
        .accessibilityLabel(mode.toggleHelpText)
        .accessibilityIdentifier("model.quota.modeToggle")
    }
}

private struct ModelQuotaRefreshButton: View {
    let loading: Bool
    let showSpinner: Bool
    let onRefresh: () -> Void

    init(loading: Bool, showSpinner: Bool, onRefresh: @escaping () -> Void) {
        self.loading = loading
        self.showSpinner = showSpinner
        self.onRefresh = onRefresh
    }

    var body: some View {
        Button(action: onRefresh) {
            Group {
                if showSpinner {
                    ProgressView()
                        .controlSize(.small)
                        .frame(width: 16, height: 16)
                } else {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(.secondary)
                        .opacity(loading ? 0.35 : 1.0)
                }
            }
            .frame(width: 24, height: 24)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(loading)
        #if os(macOS)
        .help("立即刷新额度")
        #endif
        .accessibilityLabel("刷新额度")
        .accessibilityIdentifier("model.quota.refresh")
    }
}

private struct ModelQuotaContentBody: View {
    let snapshot: ModelQuotaSnapshot?
    let loading: Bool
    let errorMessage: String?
    let displayMode: ModelQuotaDisplayMode
    let onRefresh: () -> Void

    init(
        snapshot: ModelQuotaSnapshot?,
        loading: Bool,
        errorMessage: String?,
        displayMode: ModelQuotaDisplayMode,
        onRefresh: @escaping () -> Void
    ) {
        self.snapshot = snapshot
        self.loading = loading
        self.errorMessage = errorMessage
        self.displayMode = displayMode
        self.onRefresh = onRefresh
    }

    private var isRefreshingExisting: Bool {
        loading && snapshot != nil
    }

    var body: some View {
        Group {
            if let errorMessage, !errorMessage.isEmpty, snapshot == nil {
                errorRow(errorMessage)
            } else if loading && snapshot == nil {
                ModelQuotaSkeletonView()
            } else if let snapshot {
                if !snapshot.supported {
                    Text("当前自定义接口暂不支持自动查询远程额度（支持 Codex、Claude、Antigravity、MiniMax、DeepSeek、智谱 GLM、Kimi）。")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("model.quota.unsupported")
                } else if snapshot.status == "error" && !snapshot.hasDisplayContent {
                    errorRow(snapshot.error.isEmpty ? "暂时无法获取额度信息，请稍后重试。" : snapshot.error)
                } else if snapshot.status == "unavailable" && !snapshot.hasDisplayContent {
                    Text(verbatim: snapshot.error.isEmpty ? "当前账号暂未返回可用额度信息。" : snapshot.error)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("model.quota.unavailable")
                } else {
                    VStack(alignment: .leading, spacing: 12) {
                        if !snapshot.buckets.isEmpty {
                            let distinctGroups = Set(snapshot.buckets.map(\.group).filter { !$0.isEmpty })
                            let showGroupPrefix = distinctGroups.count > 1
                            ForEach(snapshot.buckets) { bucket in
                                ModelQuotaBucketRow(
                                    bucket: bucket,
                                    showGroupPrefix: showGroupPrefix,
                                    displayMode: displayMode
                                )
                            }
                        }

                        if !snapshot.balanceText.isEmpty {
                            if !snapshot.buckets.isEmpty {
                                Rectangle()
                                    .fill(MoMoPalette.borderSubtle)
                                    .frame(height: 0.5)
                                    .accessibilityHidden(true)
                            }
                            HStack(spacing: 8) {
                                Text(verbatim: snapshot.balanceText)
                                    .font(.system(size: 13, weight: .medium))
                                    .foregroundStyle(snapshot.exhausted ? MoMoPalette.failure : .primary)
                                    .monospacedDigit()
                                Spacer(minLength: 0)
                                if snapshot.exhausted {
                                    Text("余额不足")
                                        .font(.system(size: 11, weight: .medium))
                                        .foregroundStyle(MoMoPalette.failure)
                                }
                            }
                            .accessibilityIdentifier("model.quota.balance")
                        } else if snapshot.buckets.isEmpty && !snapshot.summary.isEmpty {
                            Text(verbatim: snapshot.summary)
                                .font(.system(size: 13))
                                .foregroundStyle(snapshot.exhausted ? MoMoPalette.failure : .secondary)
                        }

                        if let errorMessage, !errorMessage.isEmpty {
                            Text(verbatim: errorMessage)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                }
            } else {
                Text("点击右上角刷新按钮查看当前模型额度。")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
        }
        .opacity(isRefreshingExisting ? 0.62 : 1.0)
        .animation(.easeInOut(duration: 0.18), value: isRefreshingExisting)
    }

    private func errorRow(_ message: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Text(verbatim: message)
                .font(.footnote)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
            Button("重试", action: onRefresh)
                .font(.footnote.weight(.medium))
                .disabled(loading)
        }
        .accessibilityIdentifier("model.quota.error")
    }
}

private struct ModelQuotaSkeletonView: View {
    @Environment(\.accessibilityReduceMotion) private var reducedMotion
    @State private var pulsing = false

    init() {}

    var body: some View {
        VStack(alignment: .leading, spacing: 11) {
            skeletonRow(titleWidth: 68, barScale: 1.0)
            skeletonRow(titleWidth: 52, barScale: 0.82)
            Text("正在获取额度…")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
        }
        .padding(.vertical, 2)
        .onAppear {
            guard !reducedMotion else { return }
            withAnimation(.easeInOut(duration: 1.05).repeatForever(autoreverses: true)) {
                pulsing = true
            }
        }
        .onDisappear { pulsing = false }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("正在获取额度")
        .accessibilityIdentifier("model.quota.loading")
    }

    private func skeletonRow(titleWidth: CGFloat, barScale: CGFloat) -> some View {
        let fill = MoMoPalette.ink.opacity(pulsing ? 0.14 : 0.07)
        return VStack(alignment: .leading, spacing: 6) {
            HStack {
                RoundedRectangle(cornerRadius: 4, style: .continuous)
                    .fill(fill)
                    .frame(width: titleWidth, height: 10)
                Spacer(minLength: 8)
                RoundedRectangle(cornerRadius: 4, style: .continuous)
                    .fill(fill)
                    .frame(width: 34, height: 10)
            }
            GeometryReader { proxy in
                Capsule(style: .continuous)
                    .fill(fill)
                    .frame(width: max(24, proxy.size.width * barScale), height: 6)
            }
            .frame(height: 6)
        }
        .accessibilityHidden(true)
    }
}

private struct ModelQuotaBucketRow: View {
    let bucket: ModelQuotaBucket
    let showGroupPrefix: Bool
    let displayMode: ModelQuotaDisplayMode
    @Environment(\.colorScheme) private var colorScheme

    init(bucket: ModelQuotaBucket, showGroupPrefix: Bool, displayMode: ModelQuotaDisplayMode) {
        self.bucket = bucket
        self.showGroupPrefix = showGroupPrefix
        self.displayMode = displayMode
    }

    private var titleText: String {
        if showGroupPrefix, !bucket.group.isEmpty,
           !bucket.name.localizedCaseInsensitiveContains(bucket.group) {
            return "\(bucket.group) · \(bucket.name)"
        }
        return bucket.name.isEmpty ? bucket.window : bucket.name
    }

    private var displayedPercent: Int {
        bucket.displayedPercent(showingRemaining: displayMode.showingRemaining)
    }

    private var barFraction: Double {
        max(0, min(1, Double(displayedPercent) / 100.0))
    }

    private var barColor: Color {
        ModelQuotaStyle.barColor(
            usedPercent: bucket.usedPercent,
            remainingPercent: bucket.remainingPercent,
            colorScheme: colorScheme
        )
    }

    private var statusColor: Color {
        if bucket.usedPercent >= 90 || bucket.remainingPercent == 0 {
            return ModelQuotaStyle.urgentColor
        }
        if bucket.usedPercent >= 80 {
            return ModelQuotaStyle.warningColor(for: colorScheme)
        }
        return .secondary
    }

    private var valueLabel: String {
        displayMode.showingRemaining ? "剩余 \(displayedPercent)%" : "已用 \(displayedPercent)%"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(verbatim: titleText)
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                Spacer(minLength: 8)
                Text(verbatim: valueLabel)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(statusColor)
                    .monospacedDigit()
            }

            GeometryReader { proxy in
                ZStack(alignment: .leading) {
                    Capsule(style: .continuous)
                        .fill(MoMoPalette.ink.opacity(colorScheme == .dark ? 0.13 : 0.09))
                    if barFraction > 0 {
                        Capsule(style: .continuous)
                            .fill(barColor)
                            .frame(width: max(4, proxy.size.width * barFraction))
                    }
                }
            }
            .frame(height: 6)
            .accessibilityHidden(true)

            if let countdown = bucket.formattedResetCountdown() {
                Text(verbatim: countdown)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("model.quota.bucket.\(bucket.id)")
    }
}

/// Standalone remote-fetched quota screen for iPhone Settings (loaded on demand, non-blocking).
struct RemoteModelQuotaView: View {
    let store: RemoteTaskStore
    @Environment(\.scenePhase) private var scenePhase
    @State private var snapshot: ModelQuotaSnapshot?
    @State private var loading = false
    @State private var errorMessage: String?

    init(store: RemoteTaskStore) {
        self.store = store
    }

    var body: some View {
        Form {
            Section {
                ModelQuotaCardView(
                    snapshot: snapshot,
                    loading: loading,
                    errorMessage: errorMessage,
                    onRefresh: { Task { await load(refresh: true) } }
                )
                .padding(.vertical, 4)
            } footer: {
                Text("实时查询 Mac 当前所选模型服务商的官方配额或余额接口，仅使用本机已保存的登录凭据。")
            }
        }
        #if os(macOS)
        .formStyle(.grouped)
        #endif
        .navigationTitle("模型额度")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .refreshable {
            await load(refresh: true)
        }
        .task(id: ObjectIdentifier(store)) {
            await load(refresh: false)
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                Task { await load(refresh: false) }
            }
        }
    }

    @MainActor
    private func load(refresh: Bool) async {
        guard !loading else { return }
        loading = true
        errorMessage = nil
        defer { loading = false }
        do {
            snapshot = try await store.fetchModelQuota(refresh: refresh)
        } catch {
            if error is CancellationError { return }
            if case AgentClientError.http(status: 404, code: _, message: _, retryAfter: _) = error {
                errorMessage = String(localized: "请更新 Mac 上的 MoMo 以查看模型额度。")
            } else {
                errorMessage = error.localizedDescription
            }
        }
    }
}
