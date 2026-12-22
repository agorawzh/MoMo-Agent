import AppKit
import SwiftUI

/// Orca-inspired Settings > Updates section (`UpdateStatusRow` + `AutomaticUpdatesSetting`).
struct DesktopUpdateSettingsSection: View {
    @Bindable var updater: DesktopUpdater
    let beforeQuit: () -> Void
    @State private var showDetails = false

    private var model: DesktopUpdateRowModel { updater.rowModel }

    var body: some View {
        Section("应用更新") {
            VStack(alignment: .leading, spacing: 10) {
                HStack(alignment: .center, spacing: 12) {
                    PhoneBrandIcon(size: 32)
                        .accessibilityHidden(true)

                    VStack(alignment: .leading, spacing: 3) {
                        HStack(spacing: 6) {
                            Text("MoMo Agent")
                                .font(.system(size: 13.5, weight: .semibold))
                            Text(updater.formattedCurrentVersion)
                                .font(.system(size: 11.5, weight: .medium, design: .monospaced))
                                .foregroundStyle(.secondary)
                        }

                        HStack(spacing: 8) {
                            Text(model.statusText)
                                .font(.system(size: 12))
                                .foregroundStyle(statusColor(for: model.tone))
                                .lineLimit(2)

                            if let notesURL = model.releaseNotesURL {
                                Button {
                                    NSWorkspace.shared.open(notesURL)
                                } label: {
                                    HStack(spacing: 2) {
                                        Text("更新说明")
                                        Image(systemName: "arrow.up.right")
                                            .font(.system(size: 9, weight: .semibold))
                                    }
                                    .font(.system(size: 11.5, weight: .medium))
                                    .foregroundStyle(.secondary)
                                }
                                .buttonStyle(.plain)
                                .accessibilityIdentifier("settings.updates.notes")
                            }

                            if model.detailText != nil {
                                Button(showDetails ? "隐藏详情" : "显示详情") {
                                    showDetails.toggle()
                                }
                                .buttonStyle(.plain)
                                .font(.system(size: 11.5, weight: .medium))
                                .foregroundStyle(.secondary)
                                .accessibilityIdentifier("settings.updates.detailsToggle")
                            }
                        }
                    }

                    Spacer(minLength: 10)

                    HStack(spacing: 6) {
                        if model.showSecondaryRefresh {
                            Button {
                                updater.checkForUpdates(userInitiated: true)
                            } label: {
                                Image(systemName: "arrow.clockwise")
                                    .font(.system(size: 12, weight: .medium))
                            }
                            .buttonStyle(.bordered)
                            .help("重新检查更新")
                            .accessibilityLabel("重新检查更新")
                            .accessibilityIdentifier("settings.updates.refresh")
                        }

                        primaryActionButton
                    }
                }

                if case .downloading(_, let fraction, let received, let total) = updater.status {
                    VStack(alignment: .leading, spacing: 4) {
                        ProgressView(value: fraction)
                            .progressViewStyle(.linear)
                        HStack {
                            Text(formatTransfer(received: received, total: total))
                                .font(.system(size: 11, design: .monospaced))
                                .foregroundStyle(.secondary)
                            Spacer()
                            Button("取消") { updater.cancelDownload() }
                                .buttonStyle(.plain)
                                .font(.system(size: 11.5, weight: .medium))
                                .foregroundStyle(.secondary)
                        }
                    }
                } else if case .verifying = updater.status {
                    ProgressView()
                        .progressViewStyle(.linear)
                }

                if showDetails, let detail = model.detailText {
                    VStack(alignment: .leading, spacing: 6) {
                        Text(detail)
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                            .textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                        if model.showManualDownloadLink {
                            Button("前往下载页手动安装") {
                                updater.openManualDownloadPage()
                            }
                            .buttonStyle(.link)
                            .font(.system(size: 11.5, weight: .medium))
                        }
                    }
                    .padding(10)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(MoMoPalette.hoverFill, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
            }
            .padding(.vertical, 2)

            HStack(alignment: .center, spacing: 12) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("自动更新").font(.system(size: 14))
                    Text(updater.automaticMode.modeDescription)
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 16)
                Picker("自动更新", selection: $updater.automaticMode) {
                    ForEach(DesktopAutomaticUpdateMode.allCases) { mode in
                        Text(mode.shortLabel).tag(mode)
                    }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 224)
                .accessibilityIdentifier("settings.updates.mode")
            }
        }
    }

    @ViewBuilder
    private var primaryActionButton: some View {
        switch model.primaryAction {
        case .none:
            ProgressView()
                .controlSize(.small)
                .frame(width: 24)
        case .check, .retryCheck:
            Button {
                updater.performPrimaryAction(beforeQuit: beforeQuit)
            } label: {
                ZStack {
                    Text(model.primaryAction == .check ? "检查更新" : "重试")
                        .opacity(model.primaryBusy ? 0 : 1)
                    if model.primaryBusy {
                        ProgressView().controlSize(.small)
                    }
                }
            }
            .buttonStyle(.bordered)
            .disabled(model.primaryBusy)
            .accessibilityIdentifier("settings.getUpdates")
        case .download, .retryDownload:
            Button(model.primaryAction == .download ? "更新" : "重试下载") {
                updater.performPrimaryAction(beforeQuit: beforeQuit)
            }
            .buttonStyle(.borderedProminent)
            .accessibilityIdentifier("settings.updates.download")
        case .restart, .retryInstall:
            Button {
                updater.performPrimaryAction(beforeQuit: beforeQuit)
            } label: {
                HStack(spacing: 5) {
                    if model.primaryBusy { ProgressView().controlSize(.small) }
                    Text(model.primaryAction == .restart ? "重启并更新" : "重试安装")
                }
            }
            .buttonStyle(.borderedProminent)
            .disabled(model.primaryBusy)
            .accessibilityIdentifier("settings.updates.restart")
        }
    }

    private func statusColor(for tone: DesktopUpdateRowModel.Tone) -> Color {
        switch tone {
        case .normal: return .secondary
        case .accent: return MoMoPalette.ink
        case .destructive: return MoMoPalette.failure
        }
    }
}

/// Orca-inspired bottom-right floating update notification card for MoMo Mac desktop.
struct DesktopFloatingUpdateCard: View {
    @Bindable var updater: DesktopUpdater
    let beforeQuit: () -> Void
    @Environment(\.accessibilityReduceMotion) private var reducedMotion

    var body: some View {
        if updater.isFloatingCardVisible {
            cardContent
                .padding(14)
                .frame(width: 316, alignment: .leading)
                .momoElevatedCard(cornerRadius: 14, shadowStrength: 1.8)
                .transition(reducedMotion ? .opacity : .move(edge: .bottom).combined(with: .opacity))
                .accessibilityIdentifier("desktop.updateCard")
        }
    }

    @ViewBuilder
    private var cardContent: some View {
        switch updater.status {
        case .checking:
            HStack(spacing: 10) {
                ProgressView().controlSize(.small)
                Text("正在检查更新…")
                    .font(.system(size: 13, weight: .medium))
                Spacer()
                closeButton(help: "收起") { updater.collapseFloatingCard() }
            }

        case .upToDate:
            HStack(spacing: 10) {
                Image(systemName: "checkmark.circle.fill")
                    .font(.system(size: 15))
                    .foregroundStyle(MoMoPalette.success)
                VStack(alignment: .leading, spacing: 2) {
                    Text("已是最新版本")
                        .font(.system(size: 13, weight: .semibold))
                    Text("当前版本 \(updater.formattedCurrentVersion)")
                        .font(.system(size: 11.5))
                        .foregroundStyle(MoMoPalette.muted)
                }
                Spacer()
                closeButton(help: "关闭") { updater.dismissCurrentOffer() }
            }

        case .available(let release, _):
            VStack(alignment: .leading, spacing: 10) {
                HStack(alignment: .top, spacing: 8) {
                    Image(systemName: "arrow.down.circle.fill")
                        .font(.system(size: 16))
                        .foregroundStyle(MoMoPalette.ink)
                        .padding(.top, 1)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("发现新版本 v\(release.version.description)")
                            .font(.system(size: 13.5, weight: .semibold))
                        Text("当前 \(updater.formattedCurrentVersion)")
                            .font(.system(size: 11.5))
                            .foregroundStyle(MoMoPalette.muted)
                    }
                    Spacer()
                    closeButton(help: "稍后提醒") { updater.dismissCurrentOffer() }
                }

                if !release.summaryLines.isEmpty {
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(release.summaryLines.prefix(3), id: \.self) { line in
                            Text("· \(line)")
                                .font(.system(size: 12))
                                .foregroundStyle(MoMoPalette.muted)
                                .lineLimit(2)
                        }
                    }
                }

                HStack(spacing: 8) {
                    Button("立即更新") {
                        updater.downloadAvailableUpdate()
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .accessibilityIdentifier("desktop.updateCard.update")

                    Button("更新说明") {
                        updater.openReleaseNotes()
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)

                    Spacer()
                }
            }

        case .downloading(let release, let fraction, let received, let total):
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text("正在下载 v\(release.version.description)")
                        .font(.system(size: 13, weight: .semibold))
                    Spacer()
                    let pct = Int((min(max(fraction, 0), 1) * 100).rounded())
                    Text("\(pct)%")
                        .font(.system(size: 12, weight: .medium, design: .monospaced))
                        .foregroundStyle(MoMoPalette.muted)
                    closeButton(help: "收起到侧边栏") { updater.collapseFloatingCard() }
                }
                ProgressView(value: fraction)
                    .progressViewStyle(.linear)
                HStack {
                    Text(formatTransfer(received: received, total: total))
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(MoMoPalette.muted)
                    Spacer()
                    Button("取消") { updater.cancelDownload() }
                        .buttonStyle(.plain)
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(MoMoPalette.muted)
                }
            }

        case .verifying(let release):
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    ProgressView().controlSize(.small)
                    Text("正在校验 v\(release.version.description)…")
                        .font(.system(size: 13, weight: .semibold))
                    Spacer()
                    closeButton(help: "收起到侧边栏") { updater.collapseFloatingCard() }
                }
                Text("正在核验 SHA-256 与 Apple 公证签名。")
                    .font(.system(size: 11.5))
                    .foregroundStyle(MoMoPalette.muted)
            }

        case .readyToInstall(let release, _, let heldForActiveWork):
            VStack(alignment: .leading, spacing: 10) {
                HStack(alignment: .top, spacing: 8) {
                    Image(systemName: "sparkles")
                        .font(.system(size: 15, weight: .semibold))
                        .foregroundStyle(MoMoPalette.ink)
                        .padding(.top, 1)
                    VStack(alignment: .leading, spacing: 3) {
                        Text("MoMo Agent v\(release.version.description) 已就绪")
                            .font(.system(size: 13.5, weight: .semibold))
                        Text(heldForActiveWork
                             ? "当前有进行中任务，已暂缓自动重启，可随时点击完成更新。"
                             : "重启即可切换至最新版本，本地记录与连接设置将完整保留。")
                            .font(.system(size: 12))
                            .foregroundStyle(MoMoPalette.muted)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer()
                    closeButton(help: "稍后重启") { updater.collapseFloatingCard() }
                }

                HStack(spacing: 8) {
                    Button("重启并更新") {
                        updater.restartAndInstall(beforeQuit: beforeQuit)
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .accessibilityIdentifier("desktop.updateCard.restart")

                    Button("更新说明") {
                        updater.openReleaseNotes()
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)

                    Spacer()
                }
            }

        case .installing(let version):
            HStack(spacing: 10) {
                ProgressView().controlSize(.small)
                VStack(alignment: .leading, spacing: 2) {
                    Text("正在安装 v\(version)…")
                        .font(.system(size: 13, weight: .semibold))
                    Text("正在安全停止后台服务并重启应用。")
                        .font(.system(size: 11.5))
                        .foregroundStyle(MoMoPalette.muted)
                }
            }

        case .failed(let phase, let version, let message, let retryable, _):
            VStack(alignment: .leading, spacing: 9) {
                HStack(alignment: .top, spacing: 8) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 14))
                        .foregroundStyle(MoMoPalette.failure)
                        .padding(.top, 1)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(failureTitle(phase: phase, version: version))
                            .font(.system(size: 13, weight: .semibold))
                        Text(message)
                            .font(.system(size: 11.5))
                            .foregroundStyle(MoMoPalette.muted)
                            .lineLimit(3)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer()
                    closeButton(help: "关闭") { updater.dismissCurrentOffer() }
                }

                HStack(spacing: 8) {
                    if retryable {
                        Button("重试") {
                            updater.performPrimaryAction(beforeQuit: beforeQuit)
                        }
                        .buttonStyle(.borderedProminent)
                        .controlSize(.small)
                    }
                    Button("手动下载") {
                        updater.openManualDownloadPage()
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    Spacer()
                }
            }

        case .idle:
            EmptyView()
        }
    }

    private func closeButton(help: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: "xmark")
                .font(.system(size: 10.5, weight: .semibold))
                .foregroundStyle(MoMoPalette.muted)
                .frame(width: 20, height: 20)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(help)
        .accessibilityLabel(help)
    }

    private func failureTitle(phase: DesktopUpdateFailurePhase, version: String?) -> String {
        switch phase {
        case .check:
            return String(localized: "检查更新失败")
        case .download:
            return version.map { String(localized: "下载 v\($0) 失败") } ?? String(localized: "下载更新失败")
        case .install:
            return version.map { String(localized: "安装 v\($0) 失败") } ?? String(localized: "安装更新失败")
        }
    }
}

/// Compact indicator placed in the sidebar rail above Settings when an update is minimized.
struct DesktopSidebarUpdateButton: View {
    let tooltip: String
    let ready: Bool
    let action: () -> Void
    @State private var hovered = false

    var body: some View {
        Button(action: action) {
            VStack(spacing: 3) {
                ZStack(alignment: .topTrailing) {
                    Image(systemName: ready ? "arrow.clockwise.circle.fill" : "arrow.down.circle")
                        .font(.system(size: 15.5, weight: .medium))
                        .foregroundStyle(ready ? MoMoPalette.ink : (hovered ? MoMoPalette.ink : MoMoPalette.muted))
                        .frame(width: 42, height: 32)
                        .background(
                            hovered ? MoMoPalette.hoverFill : (ready ? MoMoPalette.activeFill : Color.clear),
                            in: RoundedRectangle(cornerRadius: 11, style: .continuous)
                        )
                    Circle()
                        .fill(ready ? MoMoPalette.success : Color.orange)
                        .frame(width: 6.5, height: 6.5)
                        .offset(x: -5, y: 4)
                }
                Text(ready ? "重启" : "更新")
                    .font(.system(size: 10.5, weight: ready ? .semibold : .regular))
                    .foregroundStyle(ready ? MoMoPalette.ink : MoMoPalette.muted)
                    .lineLimit(1)
            }
            .frame(width: 58)
            .padding(.vertical, 2)
            .contentShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
        .buttonStyle(MoMoPressableButtonStyle(scale: 0.95))
        .onHover { hovered = $0 }
        .help(tooltip)
        .accessibilityIdentifier("desktop.sidebar.update")
    }
}

private func formatTransfer(received: Int64, total: Int64?) -> String {
    let recMiB = Double(received) / 1_048_576.0
    if let total, total > 0 {
        let totalMiB = Double(total) / 1_048_576.0
        return String(format: "%.1f / %.1f MiB", recMiB, totalMiB)
    }
    return String(format: "%.1f MiB", recMiB)
}
