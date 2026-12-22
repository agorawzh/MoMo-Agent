import SwiftUI
import MoMoAgentClient
#if os(macOS)
import AppKit
#elseif os(iOS)
import UIKit
#endif

/// Shared privacy-safe diagnostics upload & export controls used in both Mac Settings and iPhone Settings.
struct DiagnosticsUploadSection: View {
    let canUpload: Bool
    let unavailableHint: String?
    let onUpload: @MainActor (String) async throws -> DiagnosticsUploadResult
    let onExport: (@MainActor (String) async throws -> DiagnosticsExportResult)?

    @State private var note = ""
    @State private var uploading = false
    @State private var exporting = false
    @State private var uploadResult: DiagnosticsUploadResult?
    @State private var exportResult: DiagnosticsExportResult?
    @State private var errorMessage: String?
    @State private var copied = false

    init(
        canUpload: Bool = true,
        unavailableHint: String? = nil,
        onUpload: @escaping @MainActor (String) async throws -> DiagnosticsUploadResult,
        onExport: (@MainActor (String) async throws -> DiagnosticsExportResult)? = nil
    ) {
        self.canUpload = canUpload
        self.unavailableHint = unavailableHint
        self.onUpload = onUpload
        self.onExport = onExport
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("遇到响应超时、无法连接或异常报错时，可一键上传脱敏后的诊断日志压缩包，并将返回的诊断码发给开发者定位。")
                .font(.footnote)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            TextField("可选：简单描述遇到的问题（例如：发消息一直超时）", text: $note)
                .textFieldStyle(.roundedBorder)
                .disabled(uploading || exporting || !canUpload)
                .accessibilityIdentifier("diagnostics.note")

            HStack(spacing: 10) {
                uploadButton

                if onExport != nil {
                    Button {
                        Task { await triggerExport() }
                    } label: {
                        HStack(spacing: 6) {
                            if exporting {
                                ProgressView().controlSize(.small)
                            }
                            Text(exporting ? "导出中…" : "导出本地 ZIP")
                        }
                    }
                    .buttonStyle(.bordered)
                    .disabled(uploading || exporting)
                    .accessibilityIdentifier("diagnostics.export")
                }
            }

            if !canUpload, let hint = unavailableHint, !hint.isEmpty {
                Text(hint)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }

            if let result = uploadResult {
                uploadSuccessCard(result)
            }

            if let exported = exportResult {
                HStack(spacing: 6) {
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundStyle(.secondary)
                    Text("已导出 \(exported.filename)（\(exported.formattedSize)，共 \(exported.includedFiles.count) 个文件）")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }
                .accessibilityIdentifier("diagnostics.export.success")
            }

            if let errorMessage, !errorMessage.isEmpty {
                Text(verbatim: errorMessage)
                    .font(.footnote)
                    .foregroundStyle(MoMoPalette.failure)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("diagnostics.error")
            }

            Text("隐私保护：仅上传脱敏后的运行日志、错误统计与任务元数据；不包含聊天正文、录音转写、记忆内容与任何密钥，14 天后自动清除。")
                .font(.caption)
                .foregroundStyle(.tertiary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(.vertical, 2)
    }

    @ViewBuilder
    private var uploadButton: some View {
        #if os(iOS)
        // iOS inherits `.tint(MoMoPalette.ink)` and `.foregroundStyle(MoMoPalette.ink)` from
        // `.phonePageSurface()`, which makes `.borderedProminent` draw ink-on-ink in both Light
        // and Dark Mode. Use `ClientPrimaryButton` so fill, label, and spinner stay high-contrast.
        Button {
            Task { await triggerUpload() }
        } label: {
            HStack(spacing: 6) {
                if !uploading {
                    Image(systemName: "icloud.and.arrow.up")
                }
                Text(uploading ? "正在打包上传…" : "一键上传诊断日志")
            }
        }
        .buttonStyle(ClientPrimaryButton(isLoading: uploading, fillsWidth: onExport == nil))
        .disabled(!canUpload || uploading || exporting)
        .accessibilityIdentifier("diagnostics.upload")
        #else
        Button {
            Task { await triggerUpload() }
        } label: {
            HStack(spacing: 6) {
                if uploading {
                    ProgressView().controlSize(.small)
                } else {
                    Image(systemName: "icloud.and.arrow.up")
                }
                Text(uploading ? "正在打包上传…" : "一键上传诊断日志")
            }
        }
        .buttonStyle(.borderedProminent)
        .disabled(!canUpload || uploading || exporting)
        .accessibilityIdentifier("diagnostics.upload")
        #endif
    }

    @ViewBuilder
    private func uploadSuccessCard(_ result: DiagnosticsUploadResult) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .center, spacing: 10) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("上传成功 · 诊断码")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Text(verbatim: result.bundleID)
                        .font(.system(.title3, design: .monospaced).weight(.semibold))
                        .accessibilityIdentifier("diagnostics.bundleID")
                }
                Spacer(minLength: 8)
                Button {
                    copyBundleID(result.bundleID)
                } label: {
                    Label(copied ? "已复制" : "复制诊断码", systemImage: copied ? "checkmark" : "doc.on.doc")
                }
                .buttonStyle(.bordered)
                .accessibilityIdentifier("diagnostics.copyID")
            }

            Text("已上传 \(result.formattedSize)（\(result.includedFiles.count) 个脱敏文件），请将上方诊断码发给开发者排查。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(MoMoPalette.hoverFill)
        )
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("diagnostics.upload.success")
    }

    private func triggerUpload() async {
        guard !uploading, !exporting else { return }
        uploading = true
        errorMessage = nil
        copied = false
        defer { uploading = false }
        do {
            let result = try await onUpload(note)
            uploadResult = result
            copyBundleID(result.bundleID)
        } catch is CancellationError {
        } catch {
            errorMessage = Self.readableError(error)
        }
    }

    private func triggerExport() async {
        guard let onExport, !uploading, !exporting else { return }
        exporting = true
        errorMessage = nil
        defer { exporting = false }
        do {
            exportResult = try await onExport(note)
        } catch is CancellationError {
        } catch {
            errorMessage = Self.readableError(error)
        }
    }

    private func copyBundleID(_ bundleID: String) {
        #if os(macOS)
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(bundleID, forType: .string)
        #elseif os(iOS)
        UIPasteboard.general.string = bundleID
        #endif
        copied = true
    }

    private static func readableError(_ error: Error) -> String {
        if case let AgentClientError.http(_, _, message, _) = error, let message, !message.isEmpty {
            return message
        }
        return error.localizedDescription
    }
}
