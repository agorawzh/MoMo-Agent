import SwiftUI

struct PhoneHealthSettingsView: View {
    let health: PhoneHealthSync
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                PhoneSettingsSurface {
                    HStack {
                        Text("同步给 MoMo").phoneText(.body)
                        Spacer(minLength: 16)
                        Toggle("同步给 MoMo", isOn: Binding(get: { health.enabled }, set: { enabled in
                        Task { if enabled { await health.enable() } else { await health.disable() } }
                    }))
                    .labelsHidden().tint(MoMoPalette.ink)
                    .disabled(health.isSyncing || (!health.available && !health.enabled) || health.deletionPending)
                    .accessibilityIdentifier("health.enabled")
                    }.padding(.horizontal, 18).frame(minHeight: 58)
                }
                Text("同步近 7 天睡眠、运动与心率等基础健康摘要到你的 Mac，用于对话问答与作息关怀。")
                    .phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                if !health.available { Text("此设备不支持健康数据。").phoneText(.metadata).foregroundStyle(MoMoPalette.muted) }
                if health.enabled || health.deletionPending {
                    PhoneSettingsSurface {
                        VStack(alignment: .leading, spacing: 8) {
                            if health.enabled, let date = health.lastSynced {
                                PhoneSettingsValueRow(title: "上次同步", value: Text(date, style: .relative))
                            }
                            if health.enabled && !health.deletionPending && health.available {
                                Button("补充授权睡眠、运动与体征数据") {
                                    Task { await health.reauthorize() }
                                }
                                .buttonStyle(PhoneActionButtonStyle())
                                .disabled(health.isSyncing)
                                .accessibilityIdentifier("health.reauthorize")
                            }
                            Button { Task { await health.refresh() } } label: {
                                HStack { Text(health.deletionPending ? "重试移除 Mac 副本" : "立即同步"); Spacer(); if health.isSyncing { ProgressView().controlSize(.small) } }
                            }.buttonStyle(PhoneActionButtonStyle()).disabled(health.isSyncing)
                        }.padding(18)
                    }
                    if health.enabled && !health.hasReadableData {
                        Text("暂无可读数据。可在「健康」App 检查数据和授权。")
                            .phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                    }
                }
                Text("打开 App 时自动更新；关闭后清除 Mac 上的同步副本，已有聊天保留。")
                    .phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                if let failure = health.failure {
                    Text(failure).phoneText(.metadata).foregroundStyle(MoMoPalette.failure).accessibilityIdentifier("health.error")
                }
            }.padding(24)
        }.phonePageSurface().navigationTitle("健康数据").navigationBarTitleDisplayMode(.inline)
            .accessibilityIdentifier("health.settings")
    }
}
