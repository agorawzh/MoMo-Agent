import Foundation
import ImageIO
import PDFKit
import SwiftUI
import UniformTypeIdentifiers
import WebKit
import MoMoAgentClient
#if os(macOS)
import AppKit
#else
import UIKit
#endif

extension AgentAttachment {
    var displayFormat: String {
        if recording != nil { return String(localized: "录音引用") }
        if kind == .image { return String(localized: "照片") }
        if isImmersiveStory { return name.contains("周记") ? String(localized: "周记") : "STORY" }
        if isHTMLDocument { return "HTML" }
        if isMarkdownDocument { return "MD" }
        let suffix = (name as NSString).pathExtension.uppercased()
        return suffix.isEmpty ? String(localized: "文本") : String(suffix.prefix(8))
    }
    var displaySize: String {
        if let recording { return String(localized: "\(recording.sessions.reduce(0) { $0 + $1.spanIDs.count }) 个片段") }
        return ByteCountFormatter.string(fromByteCount: Int64(byteCount), countStyle: .file)
    }
    var supportsRichDocumentPreview: Bool { text != nil && (isHTMLDocument || isMarkdownDocument) }

    var safeExportFilename: String {
        let cleaned = name
            .replacingOccurrences(of: "/", with: "-")
            .replacingOccurrences(of: ":", with: "-")
            .replacingOccurrences(of: "\0", with: "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if !cleaned.isEmpty { return cleaned }
        if isHTMLDocument { return "deliverable.html" }
        if isMarkdownDocument { return "deliverable.md" }
        return kind == .image ? "image.jpg" : "attachment.txt"
    }

    func writeTemporaryExportFile() -> URL? {
        guard let payload = data ?? text.map({ Data($0.utf8) }) ?? preview else { return nil }
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("momo-attachment-preview-\(UUID().uuidString.lowercased())", isDirectory: true)
        guard (try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)) != nil else { return nil }
        do {
            let fileURL = directory.appendingPathComponent(safeExportFilename, isDirectory: false)
            try payload.write(to: fileURL, options: .atomic)
            return fileURL
        } catch {
            try? FileManager.default.removeItem(at: directory)
            return nil
        }
    }
}

enum ClientAttachmentImportError: LocalizedError {
    case tooLarge, imageTooLarge, unreadable, unsupported, noText, tooMuchText
    var errorDescription: String? {
        switch self {
        case .tooLarge: String(localized: "这个文件超过 50 MB，请选择较小的文件。")
        case .imageTooLarge: String(localized: "图片超过 50 MB 上限，请选择较小的图片。")
        case .unreadable: String(localized: "无法读取这个文件，请重新选择。")
        case .unsupported: String(localized: "目前支持照片、PDF、HTML、Markdown 和文本文件，请选择这些格式。")
        case .noText: String(localized: "这个 PDF 没有可提取的文字。请将需要阅读的页面作为照片添加。")
        case .tooMuchText: String(localized: "文件文字过多，请拆分后再添加。")
        }
    }
}

enum ClientAttachmentImporter {
    static let allowedTypes: [UTType] = {
        var types: [UTType] = [.image, .pdf, .html, .plainText, .json, .sourceCode, .commaSeparatedText]
        if let markdown = UTType(filenameExtension: "md"), !types.contains(markdown) {
            types.append(markdown)
        }
        return types
    }()

    nonisolated static func file(_ url: URL) throws -> AgentAttachment {
        let accessed = url.startAccessingSecurityScopedResource()
        defer { if accessed { url.stopAccessingSecurityScopedResource() } }
        let properties = try url.resourceValues(forKeys: [.fileSizeKey, .contentTypeKey, .isRegularFileKey])
        guard properties.isRegularFile == true, let size = properties.fileSize, size > 0 else { throw ClientAttachmentImportError.unreadable }
        guard size <= AgentAttachment.maxAttachmentBytes else { throw ClientAttachmentImportError.tooLarge }
        let ext = url.pathExtension.lowercased()
        let type = properties.contentType ?? UTType(filenameExtension: ext)
        if type?.conforms(to: .image) == true { return try image(at: url, name: url.lastPathComponent) }
        let data = try Data(contentsOf: url, options: .mappedIfSafe)
        guard data.count <= AgentAttachment.maxAttachmentBytes else { throw ClientAttachmentImportError.tooLarge }
        let text: String
        if type?.conforms(to: .pdf) == true {
            guard let document = PDFDocument(data: data), !document.isLocked else { throw ClientAttachmentImportError.unreadable }
            guard document.pageCount <= 200 else { throw ClientAttachmentImportError.tooMuchText }
            var pages: [String] = [], count = 0
            for index in 0..<document.pageCount {
                try Task.checkCancellation()
                let page = document.page(at: index)?.string ?? ""
                count += page.utf8.count
                guard count <= 256_000 else { throw ClientAttachmentImportError.tooMuchText }
                pages.append(page)
            }
            text = pages.joined(separator: "\n\n")
            guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { throw ClientAttachmentImportError.noText }
        } else {
            let isKnownTextExt = ["md", "markdown", "html", "htm", "txt", "csv", "json"].contains(ext)
            let isSupportedType = type?.conforms(to: .text) == true || type?.conforms(to: .json) == true || type?.conforms(to: .html) == true || isKnownTextExt
            guard isSupportedType,
                  let decoded = String(data: data, encoding: .utf8), !decoded.contains("\0") else { throw ClientAttachmentImportError.unsupported }
            text = decoded
        }
        guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { throw ClientAttachmentImportError.unreadable }
        guard text.utf8.count <= 256_000 else { throw ClientAttachmentImportError.tooMuchText }
        let mediaType: String
        if ext == "html" || ext == "htm" || type?.conforms(to: .html) == true {
            mediaType = "text/html"
        } else if ext == "md" || ext == "markdown" {
            mediaType = "text/markdown"
        } else {
            mediaType = type?.preferredMIMEType ?? "text/plain"
        }
        return AgentAttachment(name: url.lastPathComponent, kind: .document, mediaType: mediaType, byteCount: data.count, text: text)
    }

    nonisolated static func image(at url: URL, name: String? = nil) throws -> AgentAttachment {
        let properties = try? url.resourceValues(forKeys: [.fileSizeKey])
        if let size = properties?.fileSize {
            guard size > 0 else { throw ClientAttachmentImportError.unreadable }
            guard size <= AgentAttachment.maxAttachmentBytes else { throw ClientAttachmentImportError.tooLarge }
        }
        let rawData = try Data(contentsOf: url, options: .mappedIfSafe)
        let resolvedName = name ?? (url.lastPathComponent.isEmpty ? nil : url.lastPathComponent)
        return try image(rawData, name: resolvedName)
    }

    nonisolated static func image(_ data: Data, name: String? = nil) throws -> AgentAttachment {
        guard !data.isEmpty else { throw ClientAttachmentImportError.unreadable }
        guard data.count <= AgentAttachment.maxAttachmentBytes else { throw ClientAttachmentImportError.imageTooLarge }
        guard let source = CGImageSourceCreateWithData(data as CFData, [kCGImageSourceShouldCache: false] as CFDictionary),
              CGImageSourceGetCount(source) > 0 else {
            throw ClientAttachmentImportError.unreadable
        }
        let payload: Data
        let mediaType: String
        let defaultExt: String
        let transcoded: Bool
        if let passthrough = passthroughFormat(for: source) {
            // Preserve the original image bytes untouched (no forced downscale or lossy re-encode).
            payload = data
            mediaType = passthrough.mediaType
            defaultExt = passthrough.ext
            transcoded = false
        } else {
            // Exotic format (e.g. TIFF/BMP/RAW): convert at full native resolution without downscaling.
            let converted = try fullResolutionFallback(from: source)
            guard converted.data.count <= AgentAttachment.maxAttachmentBytes else {
                throw ClientAttachmentImportError.imageTooLarge
            }
            payload = converted.data
            mediaType = converted.mediaType
            defaultExt = converted.ext
            transcoded = true
        }
        let finalName: String
        if let name, !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
            if (trimmed as NSString).pathExtension.isEmpty {
                finalName = "\(trimmed).\(defaultExt)"
            } else if transcoded {
                let stem = (trimmed as NSString).deletingPathExtension
                finalName = stem.isEmpty ? "\(String(localized: "照片")).\(defaultExt)" : "\(stem).\(defaultExt)"
            } else {
                finalName = trimmed
            }
        } else {
            finalName = String(localized: "照片") + ".\(defaultExt)"
        }
        let preview = try makePreviewThumbnail(from: source)
        return AgentAttachment(
            name: finalName,
            kind: .image,
            mediaType: mediaType,
            byteCount: payload.count,
            data: payload,
            preview: preview
        )
    }

    nonisolated private static func passthroughFormat(for source: CGImageSource) -> (mediaType: String, ext: String)? {
        guard let rawType = CGImageSourceGetType(source) as String?,
              let utType = UTType(rawType) else { return nil }
        if utType.conforms(to: .jpeg) { return ("image/jpeg", "jpg") }
        if utType.conforms(to: .png) { return ("image/png", "png") }
        if utType.conforms(to: .webP) { return ("image/webp", "webp") }
        if utType.conforms(to: .heic) { return ("image/heic", "heic") }
        if utType.conforms(to: .heif) { return ("image/heif", "heif") }
        if utType.conforms(to: .gif) { return ("image/gif", "gif") }
        return nil
    }

    nonisolated private static func fullResolutionFallback(from source: CGImageSource) throws -> (data: Data, mediaType: String, ext: String) {
        let props = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any]
        let width = (props?[kCGImagePropertyPixelWidth] as? Int) ?? 0
        let height = (props?[kCGImagePropertyPixelHeight] as? Int) ?? 0
        let maxSide = max(width, height)
        let hasAlpha = (props?[kCGImagePropertyHasAlpha] as? Bool) == true
        let targetType: UTType = hasAlpha ? .png : .jpeg
        let options: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: max(1, maxSide > 0 ? maxSide : 16_384),
            kCGImageSourceShouldCacheImmediately: true,
        ]
        guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else {
            throw ClientAttachmentImportError.unreadable
        }
        let output = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(output, targetType.identifier as CFString, 1, nil) else {
            throw ClientAttachmentImportError.unreadable
        }
        let destOptions: CFDictionary? = targetType == .jpeg
            ? [kCGImageDestinationLossyCompressionQuality: 0.92] as CFDictionary
            : nil
        CGImageDestinationAddImage(destination, image, destOptions)
        guard CGImageDestinationFinalize(destination) else { throw ClientAttachmentImportError.unreadable }
        return (output as Data, targetType == .png ? "image/png" : "image/jpeg", targetType == .png ? "png" : "jpg")
    }

    nonisolated private static func makePreviewThumbnail(from source: CGImageSource) throws -> Data {
        for (pixels, quality) in [(320, 0.72), (240, 0.60), (160, 0.55)] {
            let thumb = try jpeg(source, maximumPixels: pixels, quality: quality)
            if thumb.count <= 64_000 {
                return thumb
            }
        }
        return try jpeg(source, maximumPixels: 120, quality: 0.45)
    }

    nonisolated private static func jpeg(_ source: CGImageSource, maximumPixels: Int, quality: Double) throws -> Data {
        let options: [CFString: Any] = [kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true, kCGImageSourceThumbnailMaxPixelSize: maximumPixels,
            kCGImageSourceShouldCacheImmediately: true]
        guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else { throw ClientAttachmentImportError.unreadable }
        let output = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(output, UTType.jpeg.identifier as CFString, 1, nil) else { throw ClientAttachmentImportError.unreadable }
        CGImageDestinationAddImage(destination, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        guard CGImageDestinationFinalize(destination) else { throw ClientAttachmentImportError.unreadable }
        return output as Data
    }
}

struct ClientAttachmentStrip: View {
    let attachments: [AgentAttachment]
    let remove: (UUID) -> Void
    var preview: (AgentAttachment) -> Void = { _ in }

    var body: some View {
        ScrollView(.horizontal) {
            HStack(spacing: 12) {
                ForEach(attachments) { item in
                    ZStack(alignment: .topTrailing) {
                        if item.recording != nil {
                            Label(item.name, systemImage: "waveform")
                                .font(.system(size: 12, weight: .medium))
                                .padding(.leading, 12).padding(.trailing, 20)
                                .frame(height: 44)
                                .background(MoMoPalette.surface, in: RoundedRectangle(cornerRadius: 12))
                                .accessibilityIdentifier("assistant.recording-reference")
                        } else {
                            Button { preview(item) } label: {
                                Group {
                                    if let bytes = item.preview ?? item.data, let image = platformImage(from: bytes) {
                                        image.resizable().scaledToFit()
                                            .frame(width: 96, height: 96).accessibilityHidden(true)
                                    } else {
                                        VStack(alignment: .leading, spacing: 4) {
                                            Text(item.name).font(.system(size: 12)).lineLimit(2)
                                                .frame(maxWidth: .infinity, alignment: .leading)
                                            Text(item.displaySize).font(.system(size: 11)).foregroundStyle(MoMoPalette.muted)
                                            Spacer(minLength: 0)
                                            Text(item.displayFormat).font(.system(size: 10, weight: .medium))
                                                .foregroundStyle(MoMoPalette.muted).padding(.horizontal, 6).padding(.vertical, 2)
                                                .background(MoMoPalette.canvas, in: RoundedRectangle(cornerRadius: 5))
                                        }.padding(10).frame(width: 96, height: 96)
                                    }
                                }
                                .background(MoMoPalette.surface, in: RoundedRectangle(cornerRadius: 12))
                                .clipShape(RoundedRectangle(cornerRadius: 12))
                                .overlay { RoundedRectangle(cornerRadius: 12).strokeBorder(MoMoPalette.muted.opacity(0.2), lineWidth: 0.5) }
                            }
                            .buttonStyle(.plain).accessibilityLabel("预览\(item.name)")
                        }
                        Button { remove(item.id) } label: {
                            Image(systemName: "xmark").font(.system(size: 10, weight: .semibold))
                                .frame(width: 20, height: 20)
                                .background(MoMoPalette.canvas, in: Circle())
                                .overlay { Circle().strokeBorder(MoMoPalette.muted.opacity(0.25), lineWidth: 0.5) }
                                .frame(width: 36, height: 36).contentShape(Rectangle())
                        }
                        .buttonStyle(.plain).offset(x: 14, y: -14)
                        .accessibilityLabel("移除\(item.name)")
                    }
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier("assistant.attachment.\(item.id)")
                }
            }.padding(.horizontal, 12).padding(.vertical, 10)
        }.scrollIndicators(.hidden).frame(height: attachments.allSatisfy { $0.recording != nil } ? 64 : 116)
    }

    private func platformImage(from data: Data) -> Image? {
        #if os(macOS)
        guard let nsImage = NSImage(data: data) else { return nil }
        return Image(nsImage: nsImage)
        #else
        guard let uiImage = UIImage(data: data) else { return nil }
        return Image(uiImage: uiImage)
        #endif
    }
}

#if DEBUG && os(iOS)
#Preview("录音引用 · 500 个片段") {
    @Previewable @State var attachments = [
        AgentAttachment(name: "录音 · 17:21–18:59", kind: .document,
                        mediaType: "application/vnd.momo.recording-reference", byteCount: 0,
                        recording: .init(libraryID: UUID(), sessions: [
                            .init(sessionID: UUID(), version: 1, generation: 0, spanIDs: (0..<500).map { _ in UUID() })
                        ]))
    ]
    ClientAttachmentStrip(attachments: attachments, remove: { id in attachments.removeAll { $0.id == id } })
}
#endif

struct ClientAttachmentPreview: View {
    private enum DocumentDisplayMode: String, CaseIterable, Identifiable {
        case preview
        case source
        var id: String { rawValue }
    }

    #if os(iOS)
    private struct StoryShareSheetItem: Identifiable {
        let id = UUID()
        let image: UIImage
    }
    #endif

    let attachment: AgentAttachment
    var loadAttachment: (@MainActor (AgentAttachment) async throws -> AgentAttachment)? = nil
    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.openURL) private var openURL
    @State private var displayMode: DocumentDisplayMode = .preview
    @State private var loadedAttachment: AgentAttachment?
    @State private var loadingRemote = false
    @State private var remoteLoadFailed = false
    @State private var loadNonce = 0
    @State private var exportURL: URL?
    @State private var exportFailed = false
    #if os(iOS)
    @State private var storyShareItem: StoryShareSheetItem?
    #endif

    private var activeAttachment: AgentAttachment {
        if let loadedAttachment, loadedAttachment.id == attachment.id {
            return loadedAttachment
        }
        return attachment
    }

    private var loadTaskID: String {
        "\(attachment.id.uuidString)-\(loadNonce)"
    }

    var body: some View {
        if activeAttachment.isImmersiveStory, let html = activeAttachment.text {
            immersiveStoryBody(html)
        } else {
            standardPreviewBody
        }
    }

    @ViewBuilder
    private func immersiveStoryBody(_ html: String) -> some View {
        let charcoal = Color(red: 17 / 255.0, green: 17 / 255.0, blue: 16 / 255.0)
        #if os(macOS)
        ZStack(alignment: .topTrailing) {
            charcoal
            SandboxedDocumentWebView(
                mode: .html(SandboxedDocumentWebView.normalizedHTML(html)),
                dark: true,
                isStory: true,
                openExternalURL: handleStoryURL,
                onStoryShareImage: presentStoryShareImage
            )
            .accessibilityIdentifier("attachmentPreview.storyWebView")

            Button { dismiss() } label: {
                Image(systemName: "xmark")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(.white.opacity(0.84))
                    .frame(width: 30, height: 30)
                    .background(.white.opacity(0.10), in: Circle())
                    .overlay {
                        Circle().strokeBorder(.white.opacity(0.16), lineWidth: 0.5)
                    }
            }
            .buttonStyle(.plain)
            .keyboardShortcut(.cancelAction)
            .padding(.top, 14)
            .padding(.trailing, 14)
            .accessibilityLabel("关闭")
            .accessibilityIdentifier("attachmentPreview.storyClose")
        }
        .frame(minWidth: 460, idealWidth: 510, minHeight: 720, idealHeight: 790)
        #else
        ZStack(alignment: .topTrailing) {
            charcoal.ignoresSafeArea()
            SandboxedDocumentWebView(
                mode: .html(SandboxedDocumentWebView.normalizedHTML(html)),
                dark: true,
                isStory: true,
                openExternalURL: handleStoryURL,
                onStoryShareImage: presentStoryShareImage
            )
            .ignoresSafeArea()
            .accessibilityIdentifier("attachmentPreview.storyWebView")

            Button { dismiss() } label: {
                Image(systemName: "xmark")
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(.white.opacity(0.88))
                    .frame(width: 32, height: 32)
                    .background(.black.opacity(0.36), in: Circle())
                    .overlay {
                        Circle().strokeBorder(.white.opacity(0.18), lineWidth: 0.5)
                    }
            }
            .buttonStyle(.plain)
            .padding(.top, 26)
            .padding(.trailing, 18)
            .accessibilityLabel("关闭")
            .accessibilityIdentifier("attachmentPreview.storyClose")
        }
        .preferredColorScheme(.dark)
        .sheet(item: $storyShareItem) { payload in
            StoryActivityShareSheet(items: [payload.image])
                .ignoresSafeArea()
        }
        #endif
    }

    private func handleStoryURL(_ url: URL) {
        openURL(url)
        if url.scheme?.lowercased() == "momoagent" {
            dismiss()
        }
    }

    private func presentStoryShareImage(filename: String, data: Data) {
        #if os(macOS)
        let panel = NSSavePanel()
        panel.allowedContentTypes = [.png]
        panel.nameFieldStringValue = filename.hasSuffix(".png") ? filename : "\(filename).png"
        panel.canCreateDirectories = true
        panel.begin { response in
            guard response == .OK, let targetURL = panel.url else { return }
            try? data.write(to: targetURL, options: .atomic)
        }
        #else
        if let image = UIImage(data: data) {
            storyShareItem = StoryShareSheetItem(image: image)
        }
        #endif
    }

    @ViewBuilder
    private var standardPreviewBody: some View {
        let current = activeAttachment
        #if os(macOS)
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                Text(current.name).font(.headline).lineLimit(1).truncationMode(.middle)
                Text(current.displaySize)
                    .font(.caption)
                    .foregroundStyle(MoMoPalette.muted)
                Spacer(minLength: 8)
                if current.supportsRichDocumentPreview {
                    Picker("显示方式", selection: $displayMode) {
                        Text("预览").tag(DocumentDisplayMode.preview)
                        Text("源码").tag(DocumentDisplayMode.source)
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()
                    .frame(width: 132)
                    .accessibilityIdentifier("attachmentPreview.modePicker")
                }
                if let exportURL {
                    ShareLink(item: exportURL) {
                        Label("分享", systemImage: "square.and.arrow.up")
                    }
                    .accessibilityIdentifier("attachmentPreview.share")
                } else {
                    exportStatus
                }
                Button("完成") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
            Divider()
            content
                .frame(
                    minWidth: current.supportsRichDocumentPreview ? 760 : 520,
                    idealWidth: current.supportsRichDocumentPreview ? 860 : 600,
                    minHeight: current.supportsRichDocumentPreview ? 560 : 400,
                    idealHeight: current.supportsRichDocumentPreview ? 680 : 460
                )
        }
        .background(MoMoPalette.canvas)
        .task(id: loadTaskID) { await loadAndPrepareAttachment() }
        .onDisappear { cleanupExportFile() }
        #else
        NavigationStack {
            VStack(spacing: 0) {
                if current.supportsRichDocumentPreview {
                    HStack(spacing: 12) {
                        Picker("显示方式", selection: $displayMode) {
                            Text("预览").tag(DocumentDisplayMode.preview)
                            Text("源码").tag(DocumentDisplayMode.source)
                        }
                        .pickerStyle(.segmented)
                        .accessibilityIdentifier("attachmentPreview.modePicker")
                    }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 8)
                    Divider().overlay(MoMoPalette.line)
                }
                content
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
            .background(MoMoPalette.canvas)
            .phoneSoftTopEdge()
            .navigationTitle(current.name)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                if let exportURL {
                    ToolbarItem(placement: .topBarLeading) {
                        ShareLink(item: exportURL) {
                            Image(systemName: "square.and.arrow.up")
                        }
                        .accessibilityLabel("分享或导出文件")
                        .accessibilityIdentifier("attachmentPreview.share")
                    }
                } else {
                    ToolbarItem(placement: .topBarLeading) { exportStatus }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { dismiss() }
                }
            }
        }
        .task(id: loadTaskID) { await loadAndPrepareAttachment() }
        .onDisappear { cleanupExportFile() }
        #endif
    }

    @ViewBuilder private var exportStatus: some View {
        if exportFailed {
            Text("无法导出").phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
        } else {
            ProgressView().controlSize(.small).accessibilityLabel("正在准备导出")
        }
    }

    private func loadAndPrepareAttachment() async {
        guard !Task.isCancelled else { return }
        cleanupExportFile()
        exportFailed = false
        remoteLoadFailed = false
        var item = activeAttachment
        if item.needsRemotePayload {
            guard let loadAttachment else {
                remoteLoadFailed = true
                exportFailed = true
                return
            }
            loadingRemote = true
            do {
                let resolved = try await loadAttachment(item)
                guard !Task.isCancelled else { return }
                loadedAttachment = resolved
                loadingRemote = false
                item = resolved
            } catch {
                guard !Task.isCancelled else { return }
                loadingRemote = false
                remoteLoadFailed = true
                exportFailed = true
                return
            }
        }
        await prepareExportFile(for: item)
    }

    private func prepareExportFile(for item: AgentAttachment) async {
        guard !Task.isCancelled else { return }
        cleanupExportFile()
        exportFailed = false
        guard let url = await Task.detached(priority: .utility, operation: {
            item.writeTemporaryExportFile()
        }).value else {
            if !Task.isCancelled { exportFailed = true }
            return
        }
        guard !Task.isCancelled else {
            try? FileManager.default.removeItem(at: url.deletingLastPathComponent())
            return
        }
        exportURL = url
    }

    private func cleanupExportFile() {
        guard let exportURL else { return }
        let directory = exportURL.deletingLastPathComponent()
        self.exportURL = nil
        try? FileManager.default.removeItem(at: directory)
    }

    @ViewBuilder private var content: some View {
        let current = activeAttachment
        if loadingRemote {
            VStack(spacing: 10) {
                ProgressView()
                Text("正在加载附件…").phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if remoteLoadFailed {
            VStack(spacing: 10) {
                Text(current.name).phoneText(.heading)
                Text("附件暂时无法加载，请检查连接后重试").phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                Button("重试") { loadNonce &+= 1 }
                    .buttonStyle(.bordered)
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if current.kind == .image, let data = current.data ?? current.preview, let image = platformImage(from: data) {
            GeometryReader { geometry in
                image.resizable().scaledToFit()
                    .frame(width: geometry.size.width, height: geometry.size.height)
            }
        } else if let text = current.text {
            if current.supportsRichDocumentPreview && displayMode == .preview {
                if current.isHTMLDocument {
                    SandboxedDocumentWebView(
                        mode: .html(SandboxedDocumentWebView.normalizedHTML(text)),
                        dark: colorScheme == .dark,
                        openExternalURL: { openURL($0) }
                    )
                    .accessibilityIdentifier("attachmentPreview.htmlWebView")
                } else if Bundle.main.url(forResource: "markdown-document", withExtension: "html", subdirectory: "Web") != nil {
                    SandboxedDocumentWebView(
                        mode: .markdown(text),
                        dark: colorScheme == .dark,
                        openExternalURL: { openURL($0) }
                    )
                    .accessibilityIdentifier("attachmentPreview.markdownWebView")
                } else {
                    sourceTextScrollView(text, monospaced: false)
                }
            } else {
                sourceTextScrollView(text, monospaced: current.supportsRichDocumentPreview)
            }
        } else {
            VStack(spacing: 8) {
                Text(current.name).phoneText(.heading)
                Text(current.displaySize).phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                if current.data != nil && exportURL != nil {
                    Text("可分享或导出原文件").phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private func sourceTextScrollView(_ text: String, monospaced: Bool) -> some View {
        ScrollView {
            Group {
                if monospaced {
                    Text(text)
                        .font(.system(size: 13, design: .monospaced))
                } else {
                    Text(text).phoneText(.body)
                }
            }
            .foregroundStyle(MoMoPalette.ink)
            .textSelection(.enabled)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(20)
        }
        .accessibilityIdentifier("attachmentPreview.sourceText")
    }

    private func platformImage(from data: Data) -> Image? {
        #if os(macOS)
        guard let nsImage = NSImage(data: data) else { return nil }
        return Image(nsImage: nsImage)
        #else
        guard let uiImage = UIImage(data: data) else { return nil }
        return Image(uiImage: uiImage)
        #endif
    }
}

#if os(iOS)
private struct StoryActivityShareSheet: UIViewControllerRepresentable {
    let items: [Any]

    func makeUIViewController(context: Context) -> UIActivityViewController {
        UIActivityViewController(activityItems: items, applicationActivities: nil)
    }

    func updateUIViewController(_ uiViewController: UIActivityViewController, context: Context) {}
}
#endif

extension View {
    /// Presents immersive Story HTML attachments full-screen on iOS and borderless-chrome on macOS,
    /// while presenting standard documents and images in the regular preview sheet.
    @ViewBuilder
    func clientAttachmentPreviewPresenter(
        _ attachment: Binding<AgentAttachment?>,
        loadAttachment: (@MainActor (AgentAttachment) async throws -> AgentAttachment)? = nil
    ) -> some View {
        #if os(iOS)
        let storyBinding = Binding<AgentAttachment?>(
            get: { attachment.wrappedValue?.isImmersiveStory == true ? attachment.wrappedValue : nil },
            set: { newValue in
                if newValue == nil, attachment.wrappedValue?.isImmersiveStory == true {
                    attachment.wrappedValue = nil
                } else if let newValue {
                    attachment.wrappedValue = newValue
                }
            }
        )
        let sheetBinding = Binding<AgentAttachment?>(
            get: { attachment.wrappedValue?.isImmersiveStory == false ? attachment.wrappedValue : nil },
            set: { newValue in
                if newValue == nil, attachment.wrappedValue?.isImmersiveStory == false {
                    attachment.wrappedValue = nil
                } else if let newValue {
                    attachment.wrappedValue = newValue
                }
            }
        )
        self
            .fullScreenCover(item: storyBinding) { ClientAttachmentPreview(attachment: $0, loadAttachment: loadAttachment) }
            .sheet(item: sheetBinding) { ClientAttachmentPreview(attachment: $0, loadAttachment: loadAttachment) }
        #else
        self.sheet(item: attachment) { ClientAttachmentPreview(attachment: $0, loadAttachment: loadAttachment) }
        #endif
    }
}

#if os(macOS)
private typealias SandboxedWebRepresentable = NSViewRepresentable
#else
private typealias SandboxedWebRepresentable = UIViewRepresentable
#endif

struct SandboxedDocumentWebView: SandboxedWebRepresentable {
    enum Mode: Equatable {
        case html(String)
        case markdown(String)
    }

    let mode: Mode
    let dark: Bool
    var isStory: Bool = false
    var openExternalURL: (URL) -> Void = { _ in }
    var onStoryShareImage: ((String, Data) -> Void)? = nil

    static func normalizedHTML(_ raw: String) -> String {
        let header = raw.prefix(4_096)
        let lower = header.lowercased()
        let hasViewport = lower.contains("name=\"viewport\"") || lower.contains("name='viewport'") || lower.contains("name=viewport")
        if hasViewport { return raw }
        let injectedMeta = "<meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        if let headRange = header.range(of: "<head\\b[^>]*>", options: [.regularExpression, .caseInsensitive]) {
            var copy = raw
            copy.insert(contentsOf: injectedMeta, at: headRange.upperBound)
            return copy
        }
        if lower.contains("<html"),
           let htmlRange = header.range(of: "<html\\b[^>]*>", options: [.regularExpression, .caseInsensitive]) {
            var copy = raw
            copy.insert(contentsOf: "<head>\(injectedMeta)</head>", at: htmlRange.upperBound)
            return copy
        }
        return """
        <!doctype html>
        <html>
        <head>\(injectedMeta)</head>
        <body>
        \(raw)
        </body>
        </html>
        """
    }

    func makeCoordinator() -> Coordinator {
        Coordinator(mode: mode, dark: dark, openExternalURL: openExternalURL, onStoryShareImage: onStoryShareImage)
    }

    #if os(macOS)
    func makeNSView(context: Context) -> WKWebView { makeWebView(context: context) }
    func updateNSView(_ webView: WKWebView, context: Context) { updateWebView(webView, context: context) }
    static func dismantleNSView(_ webView: WKWebView, coordinator: Coordinator) { dismantle(webView, coordinator: coordinator) }
    #else
    func makeUIView(context: Context) -> WKWebView { makeWebView(context: context) }
    func updateUIView(_ webView: WKWebView, context: Context) { updateWebView(webView, context: context) }
    static func dismantleUIView(_ webView: WKWebView, coordinator: Coordinator) { dismantle(webView, coordinator: coordinator) }
    #endif

    private func makeWebView(context: Context) -> WKWebView {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.preferences.javaScriptCanOpenWindowsAutomatically = false
        if case .markdown = mode {
            configuration.userContentController.add(context.coordinator, name: "doc")
        }
        if isStory {
            configuration.userContentController.add(context.coordinator, name: "story")
            #if os(iOS)
            configuration.allowsInlineMediaPlayback = true
            configuration.mediaTypesRequiringUserActionForPlayback = []
            #endif
        }
        let web = WKWebView(frame: .zero, configuration: configuration)
        configureAppearance(web)
        web.navigationDelegate = context.coordinator
        context.coordinator.webView = web
        context.coordinator.loadInitialContent()
        return web
    }

    private func updateWebView(_ web: WKWebView, context: Context) {
        configureAppearance(web)
        context.coordinator.openExternalURL = openExternalURL
        context.coordinator.onStoryShareImage = onStoryShareImage
        context.coordinator.update(mode: mode, dark: dark)
    }

    private func configureAppearance(_ web: WKWebView) {
        #if os(iOS)
        web.overrideUserInterfaceStyle = dark ? .dark : .light
        if isStory {
            let charcoal = UIColor(red: 17 / 255.0, green: 17 / 255.0, blue: 16 / 255.0, alpha: 1)
            web.isOpaque = false
            web.backgroundColor = charcoal
            web.scrollView.backgroundColor = charcoal
            web.underPageBackgroundColor = charcoal
            web.scrollView.bounces = false
            web.scrollView.contentInsetAdjustmentBehavior = .never
        } else if case .markdown = mode {
            let canvas = UIColor(white: dark ? 22 / 255.0 : 250 / 255.0, alpha: 1)
            web.backgroundColor = canvas
            web.scrollView.backgroundColor = canvas
            web.underPageBackgroundColor = canvas
        }
        #else
        web.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
        if isStory {
            web.underPageBackgroundColor = NSColor(red: 17 / 255.0, green: 17 / 255.0, blue: 16 / 255.0, alpha: 1)
        } else if case .markdown = mode {
            web.underPageBackgroundColor = NSColor(white: dark ? 22 / 255.0 : 250 / 255.0, alpha: 1)
        }
        #endif
    }

    private static func dismantle(_ web: WKWebView, coordinator: Coordinator) {
        coordinator.webView = nil
        web.navigationDelegate = nil
        web.configuration.userContentController.removeScriptMessageHandler(forName: "doc")
        web.configuration.userContentController.removeScriptMessageHandler(forName: "story")
        web.stopLoading()
    }

    @MainActor
    final class Coordinator: NSObject, WKScriptMessageHandler, WKNavigationDelegate {
        weak var webView: WKWebView?
        private var mode: Mode
        private var dark: Bool
        var openExternalURL: (URL) -> Void
        var onStoryShareImage: ((String, Data) -> Void)?
        private var resourceDirectory: URL?
        private var markdownReady = false
        private var lastRenderedMarkdown: String?
        private var lastRenderedDark: Bool?

        init(
            mode: Mode,
            dark: Bool,
            openExternalURL: @escaping (URL) -> Void,
            onStoryShareImage: ((String, Data) -> Void)? = nil
        ) {
            self.mode = mode
            self.dark = dark
            self.openExternalURL = openExternalURL
            self.onStoryShareImage = onStoryShareImage
        }

        func loadInitialContent() {
            guard let webView else { return }
            markdownReady = false
            lastRenderedMarkdown = nil
            lastRenderedDark = nil
            switch mode {
            case .html(let html):
                resourceDirectory = nil
                webView.loadHTMLString(html, baseURL: URL(string: "about:blank"))
            case .markdown:
                if let url = Bundle.main.url(forResource: "markdown-document", withExtension: "html", subdirectory: "Web") {
                    let directory = url.deletingLastPathComponent()
                    resourceDirectory = directory
                    webView.loadFileURL(url, allowingReadAccessTo: directory)
                }
            }
        }

        func update(mode nextMode: Mode, dark nextDark: Bool) {
            let previousMode = mode
            mode = nextMode
            dark = nextDark
            switch (previousMode, nextMode) {
            case (.html(let oldHTML), .html(let newHTML)):
                if oldHTML != newHTML {
                    loadInitialContent()
                }
            case (.markdown, .markdown):
                flushMarkdownIfReady()
            default:
                loadInitialContent()
            }
        }

        private func flushMarkdownIfReady() {
            guard markdownReady, let webView, case .markdown(let markdown) = mode else { return }
            guard lastRenderedMarkdown != markdown || lastRenderedDark != dark else { return }
            lastRenderedMarkdown = markdown
            lastRenderedDark = dark
            webView.callAsyncJavaScript(
                "if (window.MoMoMarkdownDocument) window.MoMoMarkdownDocument.render({ markdown: markdown, dark: dark });",
                arguments: ["markdown": markdown, "dark": dark],
                in: nil,
                in: .page,
                completionHandler: nil
            )
        }

        func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
            guard message.webView === webView, message.frameInfo.isMainFrame,
                  let body = message.body as? [String: Any],
                  let type = body["type"] as? String else { return }
            if message.name == "story" {
                if type == "shareImage",
                   let dataURL = body["dataURL"] as? String,
                   let data = Self.decodeImageDataURL(dataURL) {
                    let rawName = (body["filename"] as? String)?
                        .replacingOccurrences(of: "/", with: "-")
                        .replacingOccurrences(of: ":", with: "-")
                        .trimmingCharacters(in: .whitespacesAndNewlines)
                    let filename = (rawName?.isEmpty == false) ? rawName! : "MoMo-Weekly.png"
                    onStoryShareImage?(filename, data)
                }
                return
            }
            switch type {
            case "ready":
                markdownReady = true
                flushMarkdownIfReady()
            case "link":
                if let raw = body["value"] as? String, let url = URL(string: raw) {
                    forwardExternalLinkIfSafe(url)
                }
            default:
                break
            }
        }

        private static func decodeImageDataURL(_ dataURL: String) -> Data? {
            let prefixes = ["data:image/png;base64,", "data:image/jpeg;base64,"]
            guard let prefix = prefixes.first(where: { dataURL.hasPrefix($0) }) else { return nil }
            let encoded = String(dataURL.dropFirst(prefix.count))
            guard !encoded.isEmpty, encoded.count <= 14_000_000 else { return nil }
            return Data(base64Encoded: encoded, options: .ignoreUnknownCharacters)
        }

        private func forwardExternalLinkIfSafe(_ url: URL) {
            switch url.scheme?.lowercased() {
            case "https", "http":
                if url.host != nil { openExternalURL(url) }
            case "momoagent":
                if url.host == "source" { openExternalURL(url) }
            default:
                break
            }
        }

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationAction: WKNavigationAction,
            decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void
        ) {
            guard let url = navigationAction.request.url else {
                decisionHandler(.cancel)
                return
            }
            let scheme = url.scheme?.lowercased() ?? ""
            switch mode {
            case .html:
                if scheme == "about" || scheme == "blob" {
                    decisionHandler(.allow)
                    return
                }
                if navigationAction.navigationType == .linkActivated || navigationAction.targetFrame == nil {
                    forwardExternalLinkIfSafe(url)
                }
                decisionHandler(.cancel)
            case .markdown:
                let isBundledDoc = url.isFileURL && url.deletingLastPathComponent() == resourceDirectory && navigationAction.navigationType == .other
                if isBundledDoc {
                    decisionHandler(.allow)
                } else {
                    if navigationAction.navigationType == .linkActivated {
                        forwardExternalLinkIfSafe(url)
                    }
                    decisionHandler(.cancel)
                }
            }
        }
    }
}
