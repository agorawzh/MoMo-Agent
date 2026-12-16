import SwiftUI

/// Unobtrusive, dismissible leaf banner shown at the top of `PhoneRootView` when a newer
/// approved release is available and has neither been deferred ("稍后再说") nor ignored ("忽略此版本").
///
/// Kept as a leaf view observing `PhoneUpdater` directly so update checks never re-evaluate
/// `PhoneRootView`'s 4-tab hierarchy or disrupt the chat composer.
struct PhoneUpdateBanner: View {
    let updater: PhoneUpdater
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency

    var body: some View {
        Group {
            if let update = updater.bannerUpdate {
                card(for: update)
                    .padding(.horizontal, 14)
                    .padding(.top, 6)
                    .padding(.bottom, 4)
                    .transition(reduceMotion ? .opacity : .move(edge: .top).combined(with: .opacity))
            }
        }
        .animation(reduceMotion ? nil : .spring(duration: 0.28, bounce: 0.0), value: updater.bannerUpdate?.releaseIdentifier)
    }

    private func card(for update: PhoneAvailableUpdate) -> some View {
        let versionLabel = update.version.displayLabel(relativeTo: updater.currentVersion)
        let subtitle = update.summaryLine() ?? defaultChannelHint(for: update.channel)

        return VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: "arrow.down.circle.fill")
                    .font(.system(size: 18, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)
                    .padding(.top, 1)
                    .accessibilityHidden(true)

                VStack(alignment: .leading, spacing: 2) {
                    Text("发现新版本 \(versionLabel)")
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(MoMoPalette.ink)
                        .lineLimit(1)

                    Text(subtitle)
                        .font(.footnote)
                        .foregroundStyle(MoMoPalette.muted)
                        .lineLimit(2)
                        .fixedSize(horizontal: false, vertical: true)
                }

                Spacer(minLength: 4)

                Button {
                    updater.deferCurrentUpdate()
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(MoMoPalette.muted)
                        .frame(width: 28, height: 28)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("稍后再说")
                .accessibilityIdentifier("app.update.banner.close")
            }

            HStack(spacing: 10) {
                Button("稍后再说") {
                    updater.deferCurrentUpdate()
                }
                .buttonStyle(.plain)
                .font(.footnote)
                .foregroundStyle(MoMoPalette.muted)
                .accessibilityIdentifier("app.update.banner.later")

                if !update.isBelowMinimumSupported(current: updater.currentVersion) {
                    Text("·")
                        .font(.footnote)
                        .foregroundStyle(MoMoPalette.tertiaryInk)
                        .accessibilityHidden(true)

                    Button("忽略此版本") {
                        updater.ignoreCurrentUpdate()
                    }
                    .buttonStyle(.plain)
                    .font(.footnote)
                    .foregroundStyle(MoMoPalette.muted)
                    .accessibilityIdentifier("app.update.banner.ignore")
                }

                Spacer(minLength: 8)

                Button {
                    Task { _ = await updater.openUpdate(update) }
                } label: {
                    Text(primaryActionTitle(for: update.channel))
                        .font(.footnote.weight(.medium))
                        .foregroundStyle(MoMoPalette.canvas)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 7)
                        .background(MoMoPalette.ink, in: Capsule())
                        .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("app.update.banner.open")
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .modifier(PhoneUpdateCardSurface(reduceTransparency: reduceTransparency))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("app.update.banner")
    }

    private func defaultChannelHint(for channel: PhoneUpdateChannel) -> String {
        switch channel {
        case .testflight:
            return String(localized: "可在 TestFlight 中更新至最新版本。")
        case .appstore:
            return String(localized: "可在 App Store 中更新至最新版本。")
        }
    }

    private func primaryActionTitle(for channel: PhoneUpdateChannel) -> String {
        switch channel {
        case .testflight:
            return String(localized: "前往更新")
        case .appstore:
            return String(localized: "前往更新")
        }
    }
}

private struct PhoneUpdateCardSurface: ViewModifier {
    let reduceTransparency: Bool

    func body(content: Content) -> some View {
        if reduceTransparency {
            content
                .background(MoMoPalette.paper, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
                .overlay {
                    RoundedRectangle(cornerRadius: 18, style: .continuous)
                        .strokeBorder(MoMoPalette.line, lineWidth: 0.75)
                        .allowsHitTesting(false)
                }
        } else {
            content.momoElevatedCard(cornerRadius: 18, shadowStrength: 1.2)
        }
    }
}

/// Subtle unread dot anchored to the Settings header icon while an unignored update is available.
/// Isolated as a leaf view so `PhoneRemoteView` does not re-evaluate on background update checks.
struct PhoneSettingsUpdateDot: View {
    let updater: PhoneUpdater?

    var body: some View {
        if updater?.hasUnignoredUpdate == true {
            Circle()
                .fill(Color(uiColor: .systemRed))
                .frame(width: 8, height: 8)
                .overlay {
                    Circle().strokeBorder(MoMoPalette.paper, lineWidth: 1.5)
                }
                .offset(x: -5, y: 5)
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
    }
}

/// Settings list row providing manual update checks, red-dot availability indicator,
/// and a detail sheet for viewing release notes or jumping to TestFlight / App Store.
struct PhoneSettingsUpdateRow: View {
    let updater: PhoneUpdater
    @State private var showingDetail = false
    @State private var openDetailAfterManualCheck = false

    var body: some View {
        Button {
            if updater.availableUpdate != nil {
                showingDetail = true
            } else {
                openDetailAfterManualCheck = true
                updater.checkForUpdates(userInitiated: true)
            }
        } label: {
            LabeledContent {
                trailingStatus
            } label: {
                Label {
                    Text("检查更新")
                } icon: {
                    Image(systemName: "arrow.down.circle")
                        .symbolVariant(.none)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .foregroundStyle(.primary)
        .disabled(updater.isChecking)
        .accessibilityIdentifier("settings.updates.check")
        .onChange(of: updater.isChecking) { wasChecking, nowChecking in
            guard wasChecking, !nowChecking, openDetailAfterManualCheck else { return }
            openDetailAfterManualCheck = false
            if updater.availableUpdate != nil {
                showingDetail = true
            }
        }
        .sheet(isPresented: $showingDetail) {
            if let update = updater.availableUpdate {
                NavigationStack {
                    PhoneUpdateDetailSheet(updater: updater, initialUpdate: update)
                }
                .presentationDetents([.medium, .large])
                .presentationDragIndicator(.visible)
            }
        }
    }

    @ViewBuilder
    private var trailingStatus: some View {
        if updater.isChecking {
            HStack(spacing: 6) {
                ProgressView().controlSize(.small)
                Text("正在检查…").foregroundStyle(.secondary)
            }
        } else if let update = updater.availableUpdate {
            HStack(spacing: 6) {
                if updater.hasUnignoredUpdate {
                    Circle()
                        .fill(Color(uiColor: .systemRed))
                        .frame(width: 7, height: 7)
                        .accessibilityIdentifier("settings.updates.badge")
                }
                if updater.isCurrentAvailableIgnored {
                    Text("有新版本 \(update.version.displayLabel(relativeTo: updater.currentVersion))（已忽略）")
                        .foregroundStyle(.secondary)
                } else {
                    Text("有新版本 \(update.version.displayLabel(relativeTo: updater.currentVersion))")
                        .foregroundStyle(MoMoPalette.ink)
                }
                Image(systemName: "chevron.right")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.tertiary)
            }
        } else if case .upToDate = updater.status {
            Text("已是最新版本")
                .foregroundStyle(.secondary)
        } else if case .failed = updater.status {
            Text("检查失败")
                .foregroundStyle(MoMoPalette.failure)
        } else {
            Text(updater.currentVersion.displayLabel())
                .foregroundStyle(.secondary)
        }
    }
}

private struct PhoneUpdateDetailSheet: View {
    let updater: PhoneUpdater
    let initialUpdate: PhoneAvailableUpdate
    @Environment(\.dismiss) private var dismiss

    private var update: PhoneAvailableUpdate {
        updater.availableUpdate ?? initialUpdate
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                HStack(spacing: 12) {
                    PhoneBrandIcon(size: 40)
                    VStack(alignment: .leading, spacing: 3) {
                        Text("发现新版本 \(update.version.displayLabel(relativeTo: updater.currentVersion))")
                            .font(.headline)
                            .foregroundStyle(MoMoPalette.ink)
                        Text("当前版本 \(updater.currentVersion.fullDisplayLabel) → \(update.version.fullDisplayLabel)")
                            .font(.footnote)
                            .foregroundStyle(MoMoPalette.muted)
                            .monospacedDigit()
                    }
                }

                if let notes = update.localizedNotes(), !notes.isEmpty {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("更新说明")
                            .font(.subheadline.weight(.medium))
                            .foregroundStyle(MoMoPalette.muted)
                        Text(notes)
                            .font(.callout)
                            .foregroundStyle(MoMoPalette.ink)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .padding(14)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(MoMoPalette.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                }

                VStack(spacing: 10) {
                    Button {
                        Task { _ = await updater.openUpdate(update) }
                    } label: {
                        Text(openButtonTitle)
                    }
                    .buttonStyle(ClientPrimaryButton())
                    .accessibilityIdentifier("settings.updates.detail.open")

                    HStack(spacing: 16) {
                        if !update.isBelowMinimumSupported(current: updater.currentVersion) {
                            if updater.isCurrentAvailableIgnored {
                                Button("恢复此版本提醒") {
                                    updater.restoreIgnoredUpdate()
                                }
                                .font(.subheadline)
                                .foregroundStyle(MoMoPalette.ink)
                                .accessibilityIdentifier("settings.updates.detail.restore")
                            } else {
                                Button("忽略此版本") {
                                    updater.ignoreCurrentUpdate()
                                    dismiss()
                                }
                                .font(.subheadline)
                                .foregroundStyle(MoMoPalette.muted)
                                .accessibilityIdentifier("settings.updates.detail.ignore")
                            }
                        }

                        Button("重新检查") {
                            updater.checkForUpdates(userInitiated: true)
                        }
                        .font(.subheadline)
                        .foregroundStyle(MoMoPalette.muted)
                        .disabled(updater.isChecking)
                        .accessibilityIdentifier("settings.updates.detail.recheck")
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.top, 4)
                }
            }
            .padding(20)
        }
        .phonePageSurface()
        .navigationTitle("软件更新")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button("完成") { dismiss() }
            }
        }
    }

    private var openButtonTitle: String {
        switch update.channel {
        case .testflight:
            return String(localized: "在 TestFlight 中更新")
        case .appstore:
            return String(localized: "在 App Store 中更新")
        }
    }
}
