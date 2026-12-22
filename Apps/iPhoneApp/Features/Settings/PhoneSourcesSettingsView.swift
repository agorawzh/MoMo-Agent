import SwiftUI
import MoMoAgentClient

extension PhoneSourceKind {
    var title: String {
        switch self {
        case .visits: String(localized: "到访地点")
        case .calendar: String(localized: "日历")
        case .reminders: String(localized: "提醒事项")
        case .motion: String(localized: "运动与出行")
        }
    }
    var symbol: String {
        switch self {
        case .visits: "location"
        case .calendar: "calendar"
        case .reminders: "checklist"
        case .motion: "figure.walk"
        }
    }
    var scope: String {
        switch self {
        case .visits: String(localized: "同步近 7 天停留与常去地点，帮助 MoMo 结合场景整理记忆与提醒。")
        case .calendar: String(localized: "只读同步近 7 天日程，用于会前提醒与安排问答，不会修改日历。")
        case .reminders: String(localized: "只读同步未完成的待办事项，帮助 MoMo 梳理优先级与临期提醒。")
        case .motion: String(localized: "只读同步近 24 小时步行、骑行或乘车状态，帮助 MoMo 避开通勤打扰。")
        }
    }
}

struct PhoneSourcesSettingsView: View {
    let sources: PhoneSourcesSync
    let kind: PhoneSourceKind
    @Environment(\.openURL) private var openURL
    private var preference: PhoneSourcesSync.Preference { sources.preference(kind) }
    private var busy: Bool { sources.busy.contains(kind) }
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                PhoneSettingsSurface {
                    HStack {
                        Text("同步给 MoMo").phoneText(.body)
                        Spacer(minLength: 16)
                        Toggle("同步给 MoMo", isOn: Binding(get: { preference.enabled }, set: { value in
                        Task { if value { await sources.enable(kind) } else { await sources.disable(kind) } }
                    }))
                    .labelsHidden().tint(MoMoPalette.ink).disabled(busy)
                    .accessibilityIdentifier("source.\(kind.rawValue).enabled")
                    }.padding(.horizontal, 18).frame(minHeight: 58)
                }
                Text(kind.scope)
                    .phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                if kind == .motion && sources.authorization(.motion) == "unavailable" {
                    Text("此设备不支持运动与出行状态检测。")
                        .phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                }
                if !preference.enabled && !sources.canPromptAuthorization(kind) && sources.authorization(kind) == "needs_permission" {
                    PhoneSettingsSurface {
                        VStack(alignment: .leading, spacing: 8) {
                            Text(kind == .visits
                                 ? "系统定位权限已关闭，无法再次弹窗。请在系统设置中开启定位权限后返回打开开关。"
                                 : "系统权限已关闭，请在系统设置中允许访问后返回打开开关。")
                                .phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                            Button("打开系统设置") {
                                if let url = URL(string: UIApplication.openSettingsURLString) { openURL(url) }
                            }
                        }.phoneText(.body).buttonStyle(PhoneActionButtonStyle()).padding(18)
                    }
                }
                if preference.enabled {
                    PhoneSettingsSurface {
                        VStack(alignment: .leading, spacing: 8) {
                            if let date = preference.lastSynced { PhoneSettingsValueRow(title: "上次同步", value: Text(date, style: .relative)) }
                            if sources.canPromptAuthorization(kind) {
                                Button(kind == .visits ? "请求定位权限" : "请求系统权限") {
                                    Task { await sources.requestPermission(kind) }
                                }.disabled(busy)
                            } else if sources.authorization(kind) == "needs_permission" {
                                Button("打开系统设置") { if let url = URL(string: UIApplication.openSettingsURLString) { openURL(url) } }
                            }
                            if kind == .visits && sources.authorization(kind) == "foreground_only" {
                                if sources.canPromptBackgroundVisits() {
                                    Button("允许后台记录到访") { sources.requestBackgroundVisits() }
                                } else {
                                    Button("在系统设置中改为「始终」以支持后台记录") {
                                        if let url = URL(string: UIApplication.openSettingsURLString) { openURL(url) }
                                    }
                                }
                            }
                            Button { Task { await sources.refresh(kind) } } label: {
                                HStack { Text("立即同步"); Spacer(); if busy { ProgressView().controlSize(.small) } }
                            }.disabled(busy)
                        }.phoneText(.body).buttonStyle(PhoneActionButtonStyle()).padding(18)
                    }
                    Text("打开 App 时自动更新；关闭后清除 Mac 上的同步副本，已有聊天保留。")
                        .phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                } else if preference.pending != nil {
                    Button { Task { await sources.refresh(kind) } } label: {
                        HStack { Text("重试移除 Mac 副本"); Spacer(); if busy { ProgressView().controlSize(.small) } }
                    }.buttonStyle(PhoneActionButtonStyle()).disabled(busy)
                }
                if let failure = sources.failures[kind] { Text(failure).phoneText(.metadata).foregroundStyle(MoMoPalette.failure) }
            }.padding(24)
        }.phonePageSurface()
        .navigationTitle(kind.title).navigationBarTitleDisplayMode(.inline)
        .accessibilityIdentifier("source.\(kind.rawValue).settings")
    }
}

struct PhoneDeviceTelemetrySettingsView: View {
    let telemetry: PhoneDeviceTelemetrySync

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                PhoneSettingsSurface {
                    HStack {
                        Text("同步给 MoMo").phoneText(.body)
                        Spacer(minLength: 16)
                        Toggle("同步给 MoMo", isOn: Binding(
                            get: { telemetry.enabled },
                            set: { value in
                                Task {
                                    if value { await telemetry.enable() }
                                    else { await telemetry.disable() }
                                }
                            }
                        ))
                        .labelsHidden().tint(MoMoPalette.ink)
                        .disabled(telemetry.isSyncing || telemetry.deletionPending)
                        .accessibilityIdentifier("deviceTelemetry.enabled")
                    }.padding(.horizontal, 18).frame(minHeight: 58)
                }
                Text("同步 iPhone 与配对 Apple Watch 的电量、充电与连接状态到本机 Mac，帮助 MoMo 在合适时机提醒充电，无需额外系统权限。")
                    .phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                if telemetry.enabled || telemetry.deletionPending {
                    PhoneSettingsSurface {
                        VStack(alignment: .leading, spacing: 8) {
                            if telemetry.enabled, let date = telemetry.lastSynced {
                                PhoneSettingsValueRow(title: "上次同步", value: Text(date, style: .relative))
                            }
                            Button { Task { await telemetry.refresh() } } label: {
                                HStack {
                                    Text(telemetry.deletionPending ? "重试移除 Mac 副本" : "立即同步")
                                    Spacer()
                                    if telemetry.isSyncing { ProgressView().controlSize(.small) }
                                }
                            }.buttonStyle(PhoneActionButtonStyle()).disabled(telemetry.isSyncing)
                        }.padding(18)
                    }
                }
                Text("打开 App 或后台同步录音时自动更新；关闭后清除 Mac 上的同步副本，已有聊天保留。")
                    .phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                if let failure = telemetry.failure {
                    Text(failure).phoneText(.metadata).foregroundStyle(MoMoPalette.failure)
                        .accessibilityIdentifier("deviceTelemetry.error")
                }
            }.padding(24)
        }
        .phonePageSurface()
        .navigationTitle("设备电量与状态")
        .navigationBarTitleDisplayMode(.inline)
        .accessibilityIdentifier("deviceTelemetry.settings")
    }
}
