import Foundation
import ImageIO
import PDFKit
import UIKit
import UniformTypeIdentifiers
import MoMoAgentClient

enum ChatAttachmentImportError: LocalizedError {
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

enum ChatAttachmentImporter {
    static let allowedTypes: [UTType] = {
        var types: [UTType] = [.image, .pdf, .html, .plainText, .json, .sourceCode, .commaSeparatedText]
        if let markdown = UTType(filenameExtension: "md"), !types.contains(markdown) {
            types.append(markdown)
        }
        return types
    }()

    nonisolated static func cameraImage(_ image: UIImage) throws -> AgentAttachment {
        try Task.checkCancellation()
        // UIImage.size is oriented, measured in points; preserve full native pixels without 1536px downscaling.
        let size = CGSize(width: image.size.width * image.scale, height: image.size.height * image.scale)
        guard size.width.isFinite, size.height.isFinite, size.width > 0, size.height > 0 else {
            throw ChatAttachmentImportError.unreadable
        }
        return try autoreleasepool {
            let bounds = CGRect(
                origin: .zero,
                size: CGSize(width: max(1, size.width.rounded()), height: max(1, size.height.rounded()))
            )
            let format = UIGraphicsImageRendererFormat()
            format.scale = 1
            format.opaque = true
            let renderer = UIGraphicsImageRenderer(size: bounds.size, format: format)
            var bytes = renderer.jpegData(withCompressionQuality: 0.92) { _ in
                image.draw(in: bounds)
            }
            if bytes.count > AgentAttachment.maxAttachmentBytes {
                bytes = renderer.jpegData(withCompressionQuality: 0.82) { _ in
                    image.draw(in: bounds)
                }
            }
            try Task.checkCancellation()
            guard bytes.count <= AgentAttachment.maxAttachmentBytes else {
                throw ChatAttachmentImportError.imageTooLarge
            }
            guard let source = CGImageSourceCreateWithData(bytes as CFData, [kCGImageSourceShouldCache: false] as CFDictionary) else {
                throw ChatAttachmentImportError.unreadable
            }
            return AgentAttachment(
                name: String(localized: "拍摄照片.jpg"),
                kind: .image,
                mediaType: "image/jpeg",
                byteCount: bytes.count,
                data: bytes,
                preview: try makePreviewThumbnail(from: source)
            )
        }
    }

    nonisolated static func file(_ url: URL) throws -> AgentAttachment {
        let accessed = url.startAccessingSecurityScopedResource()
        defer { if accessed { url.stopAccessingSecurityScopedResource() } }
        let properties = try url.resourceValues(forKeys: [.fileSizeKey, .contentTypeKey, .isRegularFileKey])
        guard properties.isRegularFile == true, let size = properties.fileSize, size > 0 else { throw ChatAttachmentImportError.unreadable }
        guard size <= AgentAttachment.maxAttachmentBytes else { throw ChatAttachmentImportError.tooLarge }
        let data = try Data(contentsOf: url, options: .mappedIfSafe)
        guard data.count <= AgentAttachment.maxAttachmentBytes else { throw ChatAttachmentImportError.tooLarge }
        let ext = url.pathExtension.lowercased()
        let type = properties.contentType ?? UTType(filenameExtension: ext)
        if type?.conforms(to: .image) == true { return try image(data, name: url.lastPathComponent) }
        let text: String
        if type?.conforms(to: .pdf) == true {
            guard let document = PDFDocument(data: data), !document.isLocked else { throw ChatAttachmentImportError.unreadable }
            guard document.pageCount <= 200 else { throw ChatAttachmentImportError.tooMuchText }
            var pages: [String] = [], count = 0
            for index in 0..<document.pageCount {
                try Task.checkCancellation()
                let page = document.page(at: index)?.string ?? ""
                count += page.utf8.count
                guard count <= 256_000 else { throw ChatAttachmentImportError.tooMuchText }
                pages.append(page)
            }
            text = pages.joined(separator: "\n\n")
            guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { throw ChatAttachmentImportError.noText }
        } else {
            let isKnownTextExt = ["md", "markdown", "html", "htm", "txt", "csv", "json"].contains(ext)
            let isSupportedType = type?.conforms(to: .text) == true || type?.conforms(to: .json) == true || type?.conforms(to: .html) == true || isKnownTextExt
            guard isSupportedType,
                  let decoded = String(data: data, encoding: .utf8), !decoded.contains("\0") else { throw ChatAttachmentImportError.unsupported }
            text = decoded
        }
        guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { throw ChatAttachmentImportError.unreadable }
        guard text.utf8.count <= 256_000 else { throw ChatAttachmentImportError.tooMuchText }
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

    nonisolated static func image(_ data: Data, name: String? = nil) throws -> AgentAttachment {
        do {
            return try ClientAttachmentImporter.image(data, name: name)
        } catch let error as ClientAttachmentImportError {
            switch error {
            case .tooLarge: throw ChatAttachmentImportError.tooLarge
            case .imageTooLarge: throw ChatAttachmentImportError.imageTooLarge
            case .unreadable: throw ChatAttachmentImportError.unreadable
            case .unsupported: throw ChatAttachmentImportError.unsupported
            case .noText: throw ChatAttachmentImportError.noText
            case .tooMuchText: throw ChatAttachmentImportError.tooMuchText
            }
        }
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
        guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else { throw ChatAttachmentImportError.unreadable }
        let output = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(output, UTType.jpeg.identifier as CFString, 1, nil) else { throw ChatAttachmentImportError.unreadable }
        CGImageDestinationAddImage(destination, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        guard CGImageDestinationFinalize(destination) else { throw ChatAttachmentImportError.unreadable }
        return output as Data
    }
}
