import SwiftUI
import MoMoAgentClient
#if os(iOS)
import UIKit
typealias PlatformIllustrationImage = UIImage
#else
import AppKit
typealias PlatformIllustrationImage = NSImage
#endif

extension Image {
    init(illustration: PlatformIllustrationImage) {
        #if os(iOS)
        self.init(uiImage: illustration)
        #else
        self.init(nsImage: illustration)
        #endif
    }
}

final class LifeIllustrationImageCache: @unchecked Sendable {
    static let shared = LifeIllustrationImageCache()
    private let cache: NSCache<NSURL, PlatformIllustrationImage> = {
        let store = NSCache<NSURL, PlatformIllustrationImage>()
        store.countLimit = 96
        store.totalCostLimit = 96 * 1024 * 1024
        return store
    }()
    private let inFlightLock = NSLock()
    private var inFlightLoads: [URL: Task<PlatformIllustrationImage?, Never>] = [:]
    private var inFlightArtworks: [URL: Task<PlatformIllustrationImage?, Never>] = [:]

    func cached(_ url: URL) -> PlatformIllustrationImage? {
        cache.object(forKey: url as NSURL)
    }

    func cachedArtwork(_ url: URL) -> PlatformIllustrationImage? {
        artworkCache.object(forKey: url as NSURL)
    }

    func swiftUIImage(_ url: URL) -> Image? {
        guard let img = cached(url) else { return nil }
        return Image(illustration: img)
    }

    private func getOrCreateLoadTask(for url: URL) -> Task<PlatformIllustrationImage?, Never> {
        inFlightLock.withLock {
            if let existing = inFlightLoads[url] { return existing }
            let created = Task.detached(priority: .userInitiated) { [self] () -> PlatformIllustrationImage? in
                defer { self.clearLoadTask(for: url) }
                let decoded: PlatformIllustrationImage?
                #if os(iOS)
                if let raw = UIImage(contentsOfFile: url.path) {
                    decoded = await raw.byPreparingForDisplay() ?? raw
                } else {
                    decoded = nil
                }
                #else
                if let data = try? Data(contentsOf: url), let raw = NSImage(data: data) {
                    decoded = raw
                } else {
                    decoded = nil
                }
                #endif
                if let decoded {
                    #if os(iOS)
                    let cost = Int(decoded.size.width * decoded.size.height * decoded.scale * decoded.scale * 4)
                    #else
                    let cost = Int(decoded.size.width * decoded.size.height * 4)
                    #endif
                    self.cache.setObject(decoded, forKey: url as NSURL, cost: max(1, cost))
                }
                return decoded
            }
            inFlightLoads[url] = created
            return created
        }
    }

    private func clearLoadTask(for url: URL) {
        inFlightLock.withLock { _ = inFlightLoads.removeValue(forKey: url) }
    }

    func load(_ url: URL) async -> PlatformIllustrationImage? {
        if let hit = cached(url) { return hit }
        return await getOrCreateLoadTask(for: url).value
    }

    private let artworkCache: NSCache<NSURL, PlatformIllustrationImage> = {
        let cache = NSCache<NSURL, PlatformIllustrationImage>()
        cache.countLimit = 96
        cache.totalCostLimit = 96 * 1024 * 1024
        return cache
    }()

    private func getOrCreateArtworkTask(for url: URL) -> Task<PlatformIllustrationImage?, Never> {
        inFlightLock.withLock {
            if let existing = inFlightArtworks[url] { return existing }
            let created = Task.detached(priority: .userInitiated) { [self] () -> PlatformIllustrationImage? in
                defer { self.clearArtworkTask(for: url) }
                guard let original = await self.load(url) else { return nil }
                let framed = Self.cropTransparentBounds(of: original)
                #if os(iOS)
                let cost = Int(framed.size.width * framed.size.height * framed.scale * framed.scale * 4)
                #else
                let cost = Int(framed.size.width * framed.size.height * 4)
                #endif
                self.artworkCache.setObject(framed, forKey: url as NSURL, cost: max(1, cost))
                return framed
            }
            inFlightArtworks[url] = created
            return created
        }
    }

    private func clearArtworkTask(for url: URL) {
        inFlightLock.withLock { _ = inFlightArtworks.removeValue(forKey: url) }
    }

    /// Frame transparent artwork for display; the original remains untouched for sharing.
    func loadArtwork(_ url: URL) async -> PlatformIllustrationImage? {
        if let cached = artworkCache.object(forKey: url as NSURL) { return cached }
        return await getOrCreateArtworkTask(for: url).value
    }

    /// Scans inward from all four edges to locate the opaque bounding box without iterating interior pixels.
    static func cropTransparentBounds(of original: PlatformIllustrationImage) -> PlatformIllustrationImage {
        #if os(iOS)
        let bitmap = original.cgImage
        #else
        let bitmap = original.cgImage(forProposedRect: nil, context: nil, hints: nil)
        #endif
        guard let image = bitmap,
              image.alphaInfo != .none, image.alphaInfo != .noneSkipFirst,
              image.alphaInfo != .noneSkipLast else { return original }
        let width = image.width, height = image.height
        guard width > 0, height > 0 else { return original }

        var rgba = [UInt8](repeating: 0, count: width * height * 4)
        let bounds: CGRect? = rgba.withUnsafeMutableBytes { bytes in
            guard let base = bytes.baseAddress,
                  let context = CGContext(
                    data: base,
                    width: width,
                    height: height,
                    bitsPerComponent: 8,
                    bytesPerRow: width * 4,
                    space: CGColorSpaceCreateDeviceRGB(),
                    bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue | CGBitmapInfo.byteOrder32Big.rawValue
                  ) else { return nil }
            context.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
            let pixels = bytes.bindMemory(to: UInt8.self)
            let rowStride = width * 4

            var top = -1
            topScan: for y in 0..<height {
                let rowStart = y * rowStride
                var x = 0
                while x < width {
                    if pixels[rowStart + x * 4 + 3] > 0 { top = y; break topScan }
                    x += 1
                }
            }
            guard top >= 0 else { return nil }

            var bottom = top
            bottomScan: for y in stride(from: height - 1, through: top, by: -1) {
                let rowStart = y * rowStride
                var x = 0
                while x < width {
                    if pixels[rowStart + x * 4 + 3] > 0 { bottom = y; break bottomScan }
                    x += 1
                }
            }

            var left = width - 1
            leftScan: for x in 0..<width {
                let colOffset = x * 4 + 3
                for y in top...bottom {
                    if pixels[y * rowStride + colOffset] > 0 { left = x; break leftScan }
                }
            }

            var right = left
            rightScan: for x in stride(from: width - 1, through: left, by: -1) {
                let colOffset = x * 4 + 3
                for y in top...bottom {
                    if pixels[y * rowStride + colOffset] > 0 { right = x; break rightScan }
                }
            }

            guard right >= left, bottom >= top else { return nil }
            let padding = CGFloat(max(right - left + 1, bottom - top + 1)) * 0.04
            return CGRect(x: left, y: top, width: right - left + 1, height: bottom - top + 1)
                .insetBy(dx: -padding, dy: -padding)
                .intersection(CGRect(x: 0, y: 0, width: width, height: height)).integral
        }
        guard let bounds, let cropped = image.cropping(to: bounds) else { return original }
        #if os(iOS)
        return UIImage(cgImage: cropped, scale: original.scale, orientation: original.imageOrientation)
        #else
        return NSImage(cgImage: cropped, size: NSSize(width: cropped.width, height: cropped.height))
        #endif
    }
}

extension LifeIllustration {
    var clockRange: String {
        let zone = TimeZone(identifier: timezone) ?? .current
        var clock = Date.FormatStyle().hour(.twoDigits(amPM: .omitted)).minute(.twoDigits)
        clock.timeZone = zone
        return Date(timeIntervalSince1970: windowStart).formatted(clock)
            + "–" + Date(timeIntervalSince1970: windowEnd).formatted(clock)
    }

    var caption: String {
        place.flatMap { $0.isEmpty ? nil : clockRange + " · " + $0 } ?? clockRange
    }

    var dateCaption: String { primaryDay + " · " + caption + (crossesMidnight ? " · " + String(localized: "跨午夜") : "") }
}

struct LifeIllustrationImageView: View {
    let url: URL
    var contentMode: ContentMode = .fit
    @State private var loaded: Image?
    @State private var loadedURL: URL?

    private var currentImage: Image? {
        if loadedURL == url, let loaded { return loaded }
        return LifeIllustrationImageCache.shared.swiftUIImage(url)
    }

    var body: some View {
        Color.clear.aspectRatio(1, contentMode: .fit)
            .overlay {
                if let img = currentImage {
                    img.resizable().aspectRatio(contentMode: contentMode)
                }
            }
            .clipped()
            .task(id: url) {
                if let hit = LifeIllustrationImageCache.shared.swiftUIImage(url) {
                    loadedURL = url
                    loaded = hit
                    return
                }
                guard let platform = await LifeIllustrationImageCache.shared.load(url), !Task.isCancelled else { return }
                loadedURL = url
                #if os(iOS)
                loaded = Image(uiImage: platform)
                #else
                loaded = Image(nsImage: platform)
                #endif
            }
    }
}

enum LifeIllustrationStickerPalette {
    static func canvas(for scheme: ColorScheme) -> Color {
        scheme == .dark
            ? Color(red: 0.075, green: 0.074, blue: 0.072)
            : Color(red: 0.969, green: 0.961, blue: 0.941)
    }

    static func glassTint(for scheme: ColorScheme) -> Color {
        scheme == .dark
            ? Color(red: 0.145, green: 0.142, blue: 0.136).opacity(0.66)
            : Color(red: 0.992, green: 0.988, blue: 0.978).opacity(0.62)
    }

    static func hairline(for scheme: ColorScheme) -> Color {
        scheme == .dark ? Color.white.opacity(0.13) : Color.black.opacity(0.085)
    }

    static func subtlePillFill(for scheme: ColorScheme) -> Color {
        scheme == .dark ? Color.white.opacity(0.085) : Color.black.opacity(0.055)
    }

    static func pillShadow(for scheme: ColorScheme) -> Color {
        scheme == .dark ? Color.black.opacity(0.40) : Color(red: 0.12, green: 0.10, blue: 0.08).opacity(0.08)
    }

    static func stickerShadow(for scheme: ColorScheme, lifted: Bool, peeking: Bool) -> (color: Color, radius: CGFloat, y: CGFloat) {
        if peeking {
            return (
                scheme == .dark ? Color.black.opacity(0.32) : Color(red: 0.12, green: 0.10, blue: 0.07).opacity(0.10),
                9,
                5
            )
        }
        if lifted {
            return (
                scheme == .dark ? Color.black.opacity(0.54) : Color(red: 0.12, green: 0.10, blue: 0.07).opacity(0.22),
                24,
                18
            )
        }
        return (
            scheme == .dark ? Color.black.opacity(0.44) : Color(red: 0.12, green: 0.10, blue: 0.07).opacity(0.14),
            14,
            9
        )
    }

    static func activeGlassTint(for scheme: ColorScheme) -> Color {
        scheme == .dark ? Color.white.opacity(0.16) : Color.black.opacity(0.08)
    }
}

/// Groups sibling Liquid Glass controls so their refractive edges blend organically on iOS 26 / macOS 26.
struct LifeIllustrationGlassContainer<Content: View>: View {
    var spacing: CGFloat = 10
    @ViewBuilder var content: () -> Content

    var body: some View {
        if #available(iOS 26, macOS 26, *) {
            GlassEffectContainer(spacing: spacing) {
                content()
            }
        } else {
            content()
        }
    }
}

private struct LifeIllustrationLiquidGlassModifier<S: InsettableShape>: ViewModifier {
    let shape: S
    let interactive: Bool
    let tint: Color?
    let fallbackRegularMaterial: Bool
    let fallbackFillOpacity: Double
    let fallbackShadowRadius: CGFloat
    let fallbackShadowY: CGFloat

    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency

    func body(content: Content) -> some View {
        if reduceTransparency {
            content
                .background(MoMoPalette.paper, in: shape)
                .overlay {
                    shape.strokeBorder(LifeIllustrationStickerPalette.hairline(for: colorScheme), lineWidth: 0.6)
                }
                .shadow(
                    color: LifeIllustrationStickerPalette.pillShadow(for: colorScheme),
                    radius: fallbackShadowRadius,
                    y: fallbackShadowY
                )
        } else if #available(iOS 26, macOS 26, *) {
            if let tint {
                if interactive {
                    content.glassEffect(.regular.tint(tint).interactive(), in: shape)
                } else {
                    content.glassEffect(.regular.tint(tint), in: shape)
                }
            } else {
                if interactive {
                    content.glassEffect(.regular.interactive(), in: shape)
                } else {
                    content.glassEffect(.regular, in: shape)
                }
            }
        } else {
            content
                .background {
                    shape
                        .fill(fallbackRegularMaterial ? AnyShapeStyle(.regularMaterial) : AnyShapeStyle(.ultraThinMaterial))
                        .overlay {
                            shape.fill(LifeIllustrationStickerPalette.glassTint(for: colorScheme).opacity(fallbackFillOpacity))
                        }
                        .overlay {
                            shape.strokeBorder(LifeIllustrationStickerPalette.hairline(for: colorScheme), lineWidth: 0.6)
                        }
                        .shadow(
                            color: LifeIllustrationStickerPalette.pillShadow(for: colorScheme),
                            radius: fallbackShadowRadius,
                            y: fallbackShadowY
                        )
                }
        }
    }
}

extension View {
    func lifeIllustrationGlassCircle(interactive: Bool = true, tint: Color? = nil) -> some View {
        modifier(
            LifeIllustrationLiquidGlassModifier(
                shape: Circle(),
                interactive: interactive,
                tint: tint,
                fallbackRegularMaterial: false,
                fallbackFillOpacity: 1.0,
                fallbackShadowRadius: 10,
                fallbackShadowY: 2
            )
        )
    }

    func lifeIllustrationGlassCapsule(interactive: Bool = true, tint: Color? = nil) -> some View {
        modifier(
            LifeIllustrationLiquidGlassModifier(
                shape: Capsule(),
                interactive: interactive,
                tint: tint,
                fallbackRegularMaterial: false,
                fallbackFillOpacity: 1.0,
                fallbackShadowRadius: 12,
                fallbackShadowY: 3
            )
        )
    }

    func lifeIllustrationGlassRoundedRect(
        cornerRadius: CGFloat,
        interactive: Bool = false,
        tint: Color? = nil
    ) -> some View {
        modifier(
            LifeIllustrationLiquidGlassModifier(
                shape: RoundedRectangle(cornerRadius: cornerRadius, style: .continuous),
                interactive: interactive,
                tint: tint,
                fallbackRegularMaterial: true,
                fallbackFillOpacity: 1.0,
                fallbackShadowRadius: 20,
                fallbackShadowY: 6
            )
        )
    }

    @ViewBuilder
    func lifeIllustrationGlassEffectID(_ id: String, in namespace: Namespace.ID) -> some View {
        if #available(iOS 26, macOS 26, *) {
            self.glassEffectID(id, in: namespace)
        } else {
            self.matchedGeometryEffect(id: id, in: namespace)
        }
    }
}

/// Renders a tight-cropped die-cut sticker directly without any rectangular frame,
/// optionally casting a whisper-subtle pearlescent sheen strictly masked to the sticker silhouette.
struct LifeIllustrationBareStickerImage: View {
    let url: URL
    var placeholderURL: URL? = nil
    var sheenOffset: CGSize = .zero
    var sheenIntensity: Double = 0

    @State private var artwork: PlatformIllustrationImage?
    @State private var loadedURL: URL?

    private var resolved: PlatformIllustrationImage? {
        if loadedURL == url, let artwork { return artwork }
        if let hit = LifeIllustrationImageCache.shared.cachedArtwork(url) { return hit }
        if let placeholderURL, let hit = LifeIllustrationImageCache.shared.cachedArtwork(placeholderURL) { return hit }
        if let raw = LifeIllustrationImageCache.shared.cached(url) { return raw }
        if let placeholderURL, let raw = LifeIllustrationImageCache.shared.cached(placeholderURL) { return raw }
        return nil
    }

    var body: some View {
        ZStack {
            if let image = resolved {
                Image(illustration: image)
                    .resizable()
                    .scaledToFit()
                    .overlay {
                        if sheenIntensity > 0.01 {
                            LinearGradient(
                                stops: [
                                    .init(color: .clear, location: 0.0),
                                    .init(color: .white.opacity(0.46 * sheenIntensity), location: 0.44),
                                    .init(color: Color(red: 1.0, green: 0.96, blue: 0.88).opacity(0.28 * sheenIntensity), location: 0.56),
                                    .init(color: .clear, location: 1.0)
                                ],
                                startPoint: UnitPoint(x: 0.12 + sheenOffset.width * 0.34, y: 0.04 + sheenOffset.height * 0.34),
                                endPoint: UnitPoint(x: 0.88 + sheenOffset.width * 0.34, y: 0.96 + sheenOffset.height * 0.34)
                            )
                            .blendMode(.plusLighter)
                            .mask {
                                Image(illustration: image)
                                    .resizable()
                                    .scaledToFit()
                            }
                            .allowsHitTesting(false)
                        }
                    }
            } else {
                ProgressView()
                    .controlSize(.small)
                    .tint(MoMoPalette.muted)
            }
        }
        .task(id: url) {
            if let hit = LifeIllustrationImageCache.shared.cachedArtwork(url) {
                loadedURL = url
                artwork = hit
                return
            }
            let framed = await LifeIllustrationImageCache.shared.loadArtwork(url)
            guard !Task.isCancelled else { return }
            loadedURL = url
            artwork = framed
        }
    }
}

extension LifeIllustrationStore {
    var settingsRowStatus: String {
        if settings.supported {
            if settings.provider == "agy" { return String(localized: "Antigravity 订阅可用") }
            return String(localized: "Codex 订阅可用")
        }
        if settings.provider == "anthropic" { return String(localized: "Claude 订阅暂不支持") }
        if !isConfigured { return String(localized: "连接 Mac 后可用") }
        if !hasLoadedSettings { return isRefreshing ? String(localized: "正在同步…") : String(localized: "连接 Mac 后同步") }
        if settings.serviceStatus == "quota_exhausted" { return String(localized: "额度已用完") }
        if settings.serviceStatus == "unavailable" { return String(localized: "暂不可用") }
        return String(localized: "需要 Codex 或 Antigravity 订阅")
    }

    var settingsDetailStatus: String {
        if settings.supported {
            if settings.provider == "agy" { return String(localized: "Antigravity 订阅可用") }
            return String(localized: "Codex 订阅可用")
        }
        if settings.provider == "anthropic" {
            return String(localized: "Claude 订阅暂不支持，切换为 Codex 或 Antigravity 订阅后可用。")
        }
        if !isConfigured { return String(localized: "连接 Mac 后可用") }
        if !hasLoadedSettings { return isRefreshing ? String(localized: "正在同步…") : String(localized: "连接 Mac 后同步") }
        if settings.serviceStatus == "quota_exhausted" {
            if settings.provider == "agy" {
                return String(localized: "Antigravity 当前额度已用完，恢复后自动继续。")
            }
            return String(localized: "当前订阅额度已用完，恢复后自动继续。")
        }
        if settings.serviceStatus == "unavailable" { return String(localized: "暂不可用") }
        return String(localized: "登录 Codex 或 Antigravity 订阅后可用。")
    }
}

struct LifeIllustrationSettingsControls: View {
    let store: LifeIllustrationStore
    @State private var saving = false
    @State private var failure: String?

    var body: some View {
        Toggle("生活插画", isOn: Binding(get: { store.settings.enabled }, set: {
            save(enabled: $0, interval: store.settings.intervalHours)
        }))
        .disabled(!store.settings.supported || saving)
        .accessibilityIdentifier("lifeIllustration.settings.enabled")
        Text("对话转录完成约 10 分钟后自动绘制当日插画，关闭后已保存的插画仍会保留。")
            .font(.footnote).foregroundStyle(.secondary)
        Text(store.settingsDetailStatus).font(.footnote).foregroundStyle(.secondary)
            .accessibilityIdentifier("lifeIllustration.settings.subscription")
            .task { await store.refresh() }
        if store.settings.pendingCount > 0 {
            Text("正在后台绘制 \(store.settings.pendingCount) 张插画")
                .font(.footnote).foregroundStyle(.secondary)
                .accessibilityIdentifier("lifeIllustration.settings.pendingCount")
        }
        if store.settings.retryableCount > 0 {
            HStack {
                Text("有 \(store.settings.retryableCount) 个历史时段尚未生成插画")
                    .font(.footnote).foregroundStyle(.secondary)
                Spacer()
                Button("补绘") { retry() }
                    .font(.footnote)
                    .disabled(!store.settings.supported || !store.settings.enabled || saving)
                    .accessibilityIdentifier("lifeIllustration.settings.retry")
            }
        }
        if let failure = failure ?? store.error {
            Text(failure).font(.footnote).foregroundStyle(MoMoPalette.failure)
        }
    }

    private func save(enabled: Bool, interval: Int) {
        saving = true
        Task {
            defer { saving = false }
            do { try await store.updateSettings(enabled: enabled, intervalHours: interval); failure = nil }
            catch { failure = error.localizedDescription }
        }
    }

    private func retry() {
        saving = true
        Task {
            defer { saving = false }
            do { try await store.retryIncomplete(); failure = nil }
            catch { failure = error.localizedDescription }
        }
    }
}

struct LifeIllustrationSettingsView: View {
    let store: LifeIllustrationStore
    var body: some View {
        Form { Section { LifeIllustrationSettingsControls(store: store) } }
            .navigationTitle("生活插画")
            #if os(iOS)
            .navigationBarTitleDisplayMode(.inline)
            #endif
    }
}

/// A3「纯粹贴纸叠」— bare die-cut kiss-cut sticker stack with 3D tilt, pearlescent sheen,
/// omnidirectional flick-to-cycle, gentle fan spread, and pinch/double-tap zoom.
struct LifeIllustrationStickerStage: View {
    let store: LifeIllustrationStore
    let items: [LifeIllustration]
    @Binding var selection: String
    let dayTitle: String
    var topChromeInset: CGFloat = 68
    var showDayInSubtitle: Bool = true
    var onZoomChanged: ((Bool) -> Void)? = nil
    let onShowSource: (LifeIllustration) -> Void
    let onDelete: (LifeIllustration) -> Void

    @State private var dragOffset: CGSize = .zero
    @State private var isDragging = false
    @State private var hoverTilt: CGSize = .zero
    @State private var isHovering = false
    @State private var exitingID: String?
    @State private var exitOffset: CGSize = .zero
    @State private var exitRotation: Double = 0
    @State private var exitResetTask: Task<Void, Never>?
    @State private var isFanned = false
    @State private var zoomScale: CGFloat = 1.0
    @State private var gestureMagnification: CGFloat = 1.0
    @State private var zoomOffset: CGSize = .zero
    @State private var zoomDragStart: CGSize = .zero
    @State private var isZoomPanning = false
    @State private var hapticCycleTick = 0
    @State private var hapticFanTick = 0

    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private var selectedIndex: Int {
        items.firstIndex { $0.id == selection } ?? 0
    }

    private var selected: LifeIllustration? {
        items.indices.contains(selectedIndex) ? items[selectedIndex] : items.first
    }

    private var previousItem: LifeIllustration? {
        selectedIndex > 0 && items.indices.contains(selectedIndex - 1) ? items[selectedIndex - 1] : nil
    }

    private var effectiveZoom: CGFloat {
        max(1.0, min(4.0, zoomScale * gestureMagnification))
    }

    private var isZoomed: Bool {
        zoomScale > 1.02 || gestureMagnification > 1.02
    }

    private var pullProgress: CGFloat {
        guard isDragging, !isZoomed else { return 0 }
        return min(1, hypot(dragOffset.width, dragOffset.height) / 115)
    }

    var body: some View {
        GeometryReader { geometry in
            let compactHeight = geometry.size.height < 640
            #if os(macOS)
            let stageHeight = max(240, min(geometry.size.height * 0.50, 400))
            let stickerSide = max(176, min(geometry.size.width * 0.44, stageHeight * 0.84, 332))
            #else
            let stageHeight = max(220, min(geometry.size.height * (compactHeight ? 0.39 : 0.43), 356))
            let stickerSide = max(172, min(geometry.size.width - 96, stageHeight * 0.84, 286))
            #endif

            ZStack {
                LifeIllustrationStickerPalette.canvas(for: colorScheme)
                    .ignoresSafeArea()
                    .contentShape(Rectangle())
                    .onTapGesture {
                        if isZoomed {
                            resetZoom()
                        } else if isFanned {
                            toggleFan()
                        }
                    }

                VStack(spacing: 0) {
                    Spacer()
                        .frame(height: topChromeInset)

                    // Quiet date & page counter line
                    if selected != nil {
                        whisperHeader(index: selectedIndex, count: items.count)
                            .opacity(isZoomed ? 0 : 1)
                            .animation(.easeOut(duration: 0.18), value: isZoomed)
                    }

                    Spacer(minLength: compactHeight ? 4 : 10)

                    // Bare Sticker Stack / Fan Stage
                    ZStack {
                        if isFanned && items.count > 6 {
                            fanGridStage(width: geometry.size.width, height: stageHeight)
                                .transition(.opacity.combined(with: .scale(scale: 0.96)))
                        } else {
                            bareStackStage(
                                stageSize: CGSize(width: geometry.size.width, height: stageHeight),
                                stickerSide: stickerSide
                            )
                        }

                        #if os(macOS)
                        if items.count > 1 && !isFanned && !isZoomed {
                            macSideNavigationArrows(width: geometry.size.width)
                        }
                        #endif
                    }
                    .frame(maxWidth: .infinity)
                    .frame(height: stageHeight)
                    .zIndex(isZoomed ? 50 : 10)

                    Spacer(minLength: compactHeight ? 6 : 12)

                    // Serene Bottom Editorial Details & Actions
                    if let selected {
                        bottomDetails(for: selected, previous: previousItem, compact: compactHeight)
                            .opacity(isZoomed ? 0.06 : 1)
                            .allowsHitTesting(!isZoomed)
                            .animation(.easeOut(duration: 0.18), value: isZoomed)
                    }

                    Spacer(minLength: compactHeight ? 10 : 18)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)

                // Minimal Liquid Glass zoom-reset pill when zoomed in
                if isZoomed {
                    VStack {
                        Spacer()
                        lifeIllustrationPillButton(
                            title: "还原大小",
                            systemImage: "arrow.down.right.and.arrow.up.left",
                            active: false
                        ) {
                            resetZoom()
                        }
                        .padding(.bottom, 28)
                        .accessibilityIdentifier("lifeIllustration.viewer.resetZoom")
                    }
                    .zIndex(60)
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("lifeIllustration.viewer")
        .sensoryFeedback(.impact(flexibility: .soft, intensity: 0.72), trigger: hapticCycleTick)
        .sensoryFeedback(.selection, trigger: hapticFanTick)
        .task(id: items.map(\.id)) {
            for item in items {
                if Task.isCancelled { return }
                if let url = store.imageURL(for: item, thumbnail: false) {
                    _ = await LifeIllustrationImageCache.shared.loadArtwork(url)
                }
            }
        }
        .onChange(of: selection) { _, _ in
            if isZoomed {
                zoomScale = 1.0
                gestureMagnification = 1.0
                zoomOffset = .zero
                onZoomChanged?(false)
            }
        }
        .onChange(of: isZoomed) { _, zoomed in
            onZoomChanged?(zoomed)
        }
        .onDisappear {
            exitResetTask?.cancel()
            exitResetTask = nil
        }
    }

    private func whisperHeader(index: Int, count: Int) -> some View {
        HStack(spacing: 6) {
            if showDayInSubtitle && !dayTitle.isEmpty {
                Text(dayTitle)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(MoMoPalette.muted)
            }
            if showDayInSubtitle && !dayTitle.isEmpty && count > 1 {
                Text("·")
                    .font(.system(size: 12))
                    .foregroundStyle(MoMoPalette.muted.opacity(0.6))
            }
            if count > 1 {
                Text(String(format: "%02d / %02d", index + 1, count))
                    .font(.system(size: 11.5, design: .monospaced))
                    .foregroundStyle(MoMoPalette.muted)
                    .contentTransition(.numericText())
                    .accessibilityIdentifier("lifeIllustration.viewer.page")
            }
        }
        .frame(height: 20)
        .animation(.snappy(duration: 0.22), value: selection)
    }

    @ViewBuilder
    private func bareStackStage(stageSize: CGSize, stickerSide: CGFloat) -> some View {
        let count = items.count
        ZStack {
            ForEach(Array(items.enumerated()), id: \.element.id) { index, item in
                let rank = (index - selectedIndex + count) % max(1, count)
                let isExiting = exitingID == item.id
                let isFront = rank == 0 && !isExiting

                if isFanned || isExiting || rank <= 2 {
                    stickerCard(
                        item: item,
                        index: index,
                        rank: rank,
                        isFront: isFront,
                        isExiting: isExiting,
                        stageSize: stageSize,
                        stickerSide: stickerSide
                    )
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .coordinateSpace(name: "stickerStage")
    }

    @ViewBuilder
    private func stickerCard(
        item: LifeIllustration,
        index: Int,
        rank: Int,
        isFront: Bool,
        isExiting: Bool,
        stageSize: CGSize,
        stickerSide: CGFloat
    ) -> some View {
        let fullURL = store.imageURL(for: item, thumbnail: false)
        let thumbURL = store.imageURL(for: item)
        let pose = cardPose(index: index, rank: rank, isFront: isFront, isExiting: isExiting, stageSize: stageSize)
        let shadow = LifeIllustrationStickerPalette.stickerShadow(
            for: colorScheme,
            lifted: isFront && (isDragging || isZoomed),
            peeking: !isFanned && !isFront && !isExiting
        )
        let tilt = activeTilt(isFront: isFront)
        let sheen = activeSheen(isFront: isFront)

        Group {
            if let url = fullURL ?? thumbURL {
                LifeIllustrationBareStickerImage(
                    url: url,
                    placeholderURL: thumbURL,
                    sheenOffset: sheen.offset,
                    sheenIntensity: sheen.intensity
                )
            } else {
                Image(systemName: "photo")
                    .font(.system(size: 32))
                    .foregroundStyle(MoMoPalette.muted)
            }
        }
        .frame(width: stickerSide, height: stickerSide)
        .overlay(alignment: .bottom) {
            if isFanned && item.id == selection {
                Capsule()
                    .fill(MoMoPalette.ink.opacity(0.65))
                    .frame(width: 18, height: 3)
                    .offset(y: 12)
                    .transition(.opacity.combined(with: .scale))
            }
        }
        .contentShape(Rectangle())
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(item.summary ?? item.caption)
        .accessibilityIdentifier(isFront && !isFanned ? "lifeIllustration.viewer.image" : "lifeIllustration.stack.card.\(item.id)")
        .accessibilityAddTraits(isFanned ? [.isButton] : [])
        .onTapGesture(count: 2) {
            guard isFront, !isFanned else { return }
            toggleDoubleTapZoom()
        }
        .onTapGesture {
            if isFanned {
                selectFromFan(item)
            } else if !isFront && !isExiting {
                selectDirectly(item)
            }
        }
        .gesture(isFront && !isFanned ? stackDragGesture(stickerSide: stickerSide) : nil)
        .simultaneousGesture(isFront && !isFanned ? magnifyGesture : nil)
        #if os(macOS)
        .onContinuousHover { phase in
            guard isFront, !isFanned, !isDragging, !isZoomed else {
                if isHovering {
                    withAnimation(.spring(response: 0.35, dampingFraction: 0.8)) {
                        isHovering = false
                        hoverTilt = .zero
                    }
                }
                return
            }
            switch phase {
            case .active(let location):
                let nx = max(-1, min(1, (location.x / max(1, stickerSide)) * 2 - 1))
                let ny = max(-1, min(1, (location.y / max(1, stickerSide)) * 2 - 1))
                isHovering = true
                hoverTilt = CGSize(width: nx, height: ny)
            case .ended:
                withAnimation(.spring(response: 0.38, dampingFraction: 0.78)) {
                    isHovering = false
                    hoverTilt = .zero
                }
            }
        }
        #endif
        .contextMenu {
            if !isZoomed {
                Button("放大查看", systemImage: "plus.magnifyingglass") {
                    toggleDoubleTapZoom()
                }
            }
            Button("查看转录", systemImage: "text.alignleft") {
                onShowSource(item)
            }
            Button("删除", systemImage: "trash", role: .destructive) {
                onDelete(item)
            }
        }
        .scaleEffect(pose.scale * (isFront && !isFanned ? effectiveZoom : 1.0))
        .rotationEffect(.degrees(pose.rotation))
        .rotation3DEffect(
            .degrees(reduceMotion ? 0 : tilt.x),
            axis: (x: 1, y: 0, z: 0),
            perspective: 0.45
        )
        .rotation3DEffect(
            .degrees(reduceMotion ? 0 : tilt.y),
            axis: (x: 0, y: 1, z: 0),
            perspective: 0.45
        )
        .shadow(color: shadow.color, radius: shadow.radius, x: 0, y: shadow.y)
        .offset(
            x: pose.offset.width + (isFront && !isFanned ? zoomOffset.width : 0),
            y: pose.offset.height + (isFront && !isFanned ? zoomOffset.height : 0)
        )
        .opacity(pose.opacity)
        .zIndex(pose.zIndex)
        .animation(
            isDragging || isZoomPanning
                ? .interactiveSpring(response: 0.22, dampingFraction: 0.86)
                : (reduceMotion ? .easeOut(duration: 0.2) : .spring(response: 0.44, dampingFraction: 0.78)),
            value: isFanned
        )
        .animation(
            reduceMotion ? .easeOut(duration: 0.2) : .spring(response: 0.42, dampingFraction: 0.80),
            value: selection
        )
    }

    private struct CardPose {
        let offset: CGSize
        let rotation: Double
        let scale: CGFloat
        let opacity: Double
        let zIndex: Double
    }

    private func cardPose(index: Int, rank: Int, isFront: Bool, isExiting: Bool, stageSize: CGSize) -> CardPose {
        if isExiting {
            return CardPose(
                offset: exitOffset,
                rotation: exitRotation,
                scale: 0.90,
                opacity: 0,
                zIndex: 140
            )
        }

        if isFanned {
            let slot = fanSlot(index: index, count: items.count, stageSize: stageSize)
            let isSelected = items.indices.contains(index) && items[index].id == selection
            return CardPose(
                offset: slot.offset,
                rotation: slot.rotation,
                scale: slot.scale * (isSelected ? 1.07 : 1.0),
                opacity: 1.0,
                zIndex: isSelected ? 60 : Double(10 + index)
            )
        }

        if isFront {
            let dragRot = Double(dragOffset.width * 0.042)
            return CardPose(
                offset: isZoomed ? .zero : dragOffset,
                rotation: isZoomed ? 0 : dragRot,
                scale: isDragging && !isZoomed ? 1.03 : 1.0,
                opacity: 1.0,
                zIndex: 100
            )
        }

        // Peeking background stickers smoothly pull forward as the top sticker is dragged away
        let p = pullProgress
        if rank == 1 {
            return CardPose(
                offset: CGSize(
                    width: lerp(42, 6, p),
                    height: lerp(14, 3, p)
                ),
                rotation: lerp(10.5, 1.5, Double(p)),
                scale: lerp(0.84, 0.95, p),
                opacity: isZoomed ? 0 : Double(lerp(0.60, 0.92, p)),
                zIndex: 90
            )
        }

        if rank == 2 {
            return CardPose(
                offset: CGSize(
                    width: lerp(-38, 22, p),
                    height: lerp(22, 16, p)
                ),
                rotation: lerp(-10.5, 4.5, Double(p)),
                scale: lerp(0.75, 0.82, p),
                opacity: isZoomed ? 0 : Double(lerp(0.34, 0.54, p)),
                zIndex: 80
            )
        }

        return CardPose(
            offset: CGSize(width: 0, height: 24),
            rotation: 0,
            scale: 0.68,
            opacity: 0,
            zIndex: 50
        )
    }

    private func fanSlot(index: Int, count: Int, stageSize: CGSize) -> (offset: CGSize, rotation: Double, scale: CGFloat) {
        let w = stageSize.width
        let h = stageSize.height
        switch count {
        case 2:
            let dx = min(w * 0.22, 98)
            return index == 0
                ? (CGSize(width: -dx, height: 6), -6.5, 0.62)
                : (CGSize(width: dx, height: -4), 6.5, 0.62)
        case 3:
            let dx = min(w * 0.29, 134)
            let offsets: [CGSize] = [
                CGSize(width: -dx, height: 18),
                CGSize(width: 0, height: -14),
                CGSize(width: dx, height: 18)
            ]
            let angles: [Double] = [-11, 0, 11]
            return (offsets[index], angles[index], 0.52)
        case 4:
            let dx = min(w * 0.22, 108)
            let dy = min(h * 0.23, 80)
            let offsets: [CGSize] = [
                CGSize(width: -dx, height: -dy),
                CGSize(width: dx, height: -dy + 6),
                CGSize(width: -dx + 6, height: dy),
                CGSize(width: dx - 4, height: dy - 4)
            ]
            let angles: [Double] = [-5.5, 4.5, 4.0, -5.0]
            return (offsets[index], angles[index], 0.49)
        case 5:
            let dxTop = min(w * 0.29, 134)
            let dxBot = min(w * 0.17, 78)
            let dy = min(h * 0.22, 76)
            let offsets: [CGSize] = [
                CGSize(width: -dxTop, height: -dy + 4),
                CGSize(width: 0, height: -dy - 6),
                CGSize(width: dxTop, height: -dy + 4),
                CGSize(width: -dxBot, height: dy + 2),
                CGSize(width: dxBot, height: dy + 2)
            ]
            let angles: [Double] = [-7.0, 0.5, 7.0, -4.5, 4.5]
            return (offsets[index], angles[index], 0.42)
        default:
            let dx = min(w * 0.29, 134)
            let dy = min(h * 0.22, 76)
            let row = index / 3
            let col = index % 3
            let x = CGFloat(col - 1) * dx
            let y = (row == 0 ? -dy : dy) + (col == 1 ? -5 : 4)
            let angles: [Double] = [-6.5, 1.5, 6.5, 4.5, -2.5, -5.5]
            return (CGSize(width: x, height: y), angles[index % angles.count], 0.40)
        }
    }

    private func fanGridStage(width: CGFloat, height: CGFloat) -> some View {
        let columnCount = width >= 540 ? 4 : 3
        let columns = Array(repeating: GridItem(.flexible(), spacing: 14), count: columnCount)
        return ScrollView(.vertical, showsIndicators: false) {
            LazyVGrid(columns: columns, spacing: 18) {
                ForEach(items) { item in
                    let active = item.id == selection
                    Button {
                        selectFromFan(item)
                    } label: {
                        VStack(spacing: 6) {
                            if let url = store.imageURL(for: item, thumbnail: false) ?? store.imageURL(for: item) {
                                LifeIllustrationBareStickerImage(url: url, placeholderURL: store.imageURL(for: item))
                                    .frame(width: 92, height: 92)
                                    .rotationEffect(.degrees(item.stickerAngle))
                                    .shadow(
                                        color: Color.black.opacity(colorScheme == .dark ? 0.38 : 0.13),
                                        radius: active ? 12 : 6,
                                        y: active ? 6 : 3
                                    )
                                    .scaleEffect(active ? 1.06 : 0.96)
                            }
                            Text(item.clock(item.windowStart))
                                .font(.system(size: 10.5, design: .monospaced))
                                .foregroundStyle(active ? MoMoPalette.ink : MoMoPalette.muted)
                        }
                        .padding(.vertical, 4)
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("lifeIllustration.stack.card.\(item.id)")
                }
            }
            .padding(.horizontal, 24)
            .padding(.vertical, 12)
        }
        .frame(height: height)
    }

    private func activeTilt(isFront: Bool) -> (x: Double, y: Double) {
        guard isFront, !isFanned, !isZoomed else { return (0, 0) }
        if isDragging {
            let pitch = max(-14, min(14, Double(-dragOffset.height / 14)))
            let yaw = max(-14, min(14, Double(dragOffset.width / 14)))
            return (pitch, yaw)
        }
        if isHovering {
            return (Double(-hoverTilt.height * 7.5), Double(hoverTilt.width * 7.5))
        }
        return (0, 0)
    }

    private func activeSheen(isFront: Bool) -> (offset: CGSize, intensity: Double) {
        guard isFront, !isFanned, !isZoomed, !reduceMotion else { return (.zero, 0) }
        let cap = colorScheme == .dark ? 0.42 : 0.34
        if isDragging {
            let nx = max(-1, min(1, dragOffset.width / 110))
            let ny = max(-1, min(1, dragOffset.height / 110))
            let strength = min(1.0, Double(hypot(nx, ny))) * cap
            return (CGSize(width: nx, height: ny), strength)
        }
        if isHovering {
            let strength = min(1.0, Double(hypot(hoverTilt.width, hoverTilt.height))) * (cap * 0.72)
            return (hoverTilt, strength)
        }
        return (.zero, 0)
    }

    private func stackDragGesture(stickerSide: CGFloat) -> some Gesture {
        DragGesture(minimumDistance: 6, coordinateSpace: .named("stickerStage"))
            .onChanged { value in
                if isZoomed {
                    if !isZoomPanning {
                        isZoomPanning = true
                        zoomDragStart = zoomOffset
                    }
                    let limit = max(40, (effectiveZoom - 1) * stickerSide * 0.65)
                    let nextX = max(-limit, min(limit, zoomDragStart.width + value.translation.width))
                    let nextY = max(-limit, min(limit, zoomDragStart.height + value.translation.height))
                    zoomOffset = CGSize(width: nextX, height: nextY)
                    return
                }
                isDragging = true
                let t = value.translation
                if items.count <= 1 {
                    // Gentle tactile rubber-band resistance for single-sticker days
                    dragOffset = CGSize(width: t.width * 0.42, height: t.height * 0.42)
                } else {
                    dragOffset = t
                }
            }
            .onEnded { value in
                if isZoomed {
                    isZoomPanning = false
                    return
                }
                let t = value.translation
                let p = value.predictedEndTranslation
                let dist = hypot(t.width, t.height)
                let predDist = hypot(p.width, p.height)

                if items.count > 1, (dist > 62 || predDist > 135) {
                    let isRightwardSwipe = (t.width > 52 && t.width > abs(t.height) * 0.82)
                        || (p.width > 125 && p.width > abs(p.height) * 0.82)
                    let delta = isRightwardSwipe ? -1 : 1
                    flickActiveSticker(delta: delta, translation: t, predicted: p)
                } else {
                    withAnimation(reduceMotion ? .easeOut(duration: 0.16) : .spring(response: 0.36, dampingFraction: 0.72)) {
                        dragOffset = .zero
                        isDragging = false
                    }
                }
            }
    }

    private var magnifyGesture: some Gesture {
        MagnifyGesture()
            .onChanged { value in
                guard !isFanned else { return }
                gestureMagnification = value.magnification
            }
            .onEnded { value in
                guard !isFanned else { return }
                let target = max(1.0, min(4.0, zoomScale * value.magnification))
                withAnimation(reduceMotion ? .easeOut(duration: 0.16) : .spring(response: 0.32, dampingFraction: 0.85)) {
                    gestureMagnification = 1.0
                    if target < 1.08 {
                        zoomScale = 1.0
                        zoomOffset = .zero
                    } else {
                        zoomScale = target
                    }
                }
            }
    }

    private func flickActiveSticker(delta: Int, translation: CGSize, predicted: CGSize) {
        guard items.count > 1, let active = selected else { return }
        let nextIndex = (selectedIndex + delta + items.count) % items.count
        let nextItem = items[nextIndex]

        let vx = abs(predicted.width) > abs(translation.width) ? predicted.width : translation.width
        let vy = abs(predicted.height) > abs(translation.height) ? predicted.height : translation.height
        let norm = max(1, hypot(vx, vy))
        let ux = vx / norm
        let uy = vy / norm
        let flyTarget = CGSize(width: ux * 330, height: uy * 260)

        exitResetTask?.cancel()
        exitingID = active.id
        exitOffset = dragOffset
        exitRotation = Double(dragOffset.width * 0.042)
        dragOffset = .zero
        isDragging = false
        hapticCycleTick += 1

        withAnimation(reduceMotion ? .easeOut(duration: 0.18) : .spring(response: 0.40, dampingFraction: 0.82)) {
            exitOffset = flyTarget
            exitRotation = Double(ux * 18)
            selection = nextItem.id
        }

        let flownID = active.id
        exitResetTask = Task {
            try? await Task.sleep(for: .milliseconds(210))
            guard !Task.isCancelled, exitingID == flownID else { return }
            var tx = Transaction()
            tx.disablesAnimations = true
            withTransaction(tx) {
                exitingID = nil
                exitOffset = .zero
                exitRotation = 0
            }
        }
    }

    private func stepBy(_ delta: Int) {
        guard items.count > 1 else { return }
        let direction: CGFloat = delta > 0 ? -1 : 1
        flickActiveSticker(
            delta: delta,
            translation: CGSize(width: direction * 90, height: -18),
            predicted: CGSize(width: direction * 220, height: -36)
        )
    }

    private func selectDirectly(_ item: LifeIllustration) {
        hapticCycleTick += 1
        withAnimation(reduceMotion ? .easeOut(duration: 0.18) : .spring(response: 0.40, dampingFraction: 0.80)) {
            selection = item.id
        }
    }

    private func selectFromFan(_ item: LifeIllustration) {
        hapticFanTick += 1
        withAnimation(reduceMotion ? .easeOut(duration: 0.2) : .spring(response: 0.44, dampingFraction: 0.80)) {
            selection = item.id
            isFanned = false
        }
    }

    private func toggleFan() {
        guard items.count > 1 else { return }
        hapticFanTick += 1
        withAnimation(reduceMotion ? .easeOut(duration: 0.2) : .spring(response: 0.44, dampingFraction: 0.80)) {
            isFanned.toggle()
        }
    }

    private func toggleDoubleTapZoom() {
        withAnimation(reduceMotion ? .easeOut(duration: 0.18) : .spring(response: 0.34, dampingFraction: 0.86)) {
            if isZoomed {
                zoomScale = 1.0
                gestureMagnification = 1.0
                zoomOffset = .zero
            } else {
                zoomScale = 2.4
                zoomOffset = .zero
            }
        }
    }

    private func resetZoom() {
        withAnimation(reduceMotion ? .easeOut(duration: 0.18) : .spring(response: 0.32, dampingFraction: 0.86)) {
            zoomScale = 1.0
            gestureMagnification = 1.0
            zoomOffset = .zero
        }
    }

    @ViewBuilder
    private func bottomDetails(for item: LifeIllustration, previous: LifeIllustration?, compact: Bool) -> some View {
        VStack(spacing: compact ? 8 : 11) {
            // Clock + stay + place
            VStack(spacing: 4) {
                HStack(spacing: 6) {
                    Text(item.clockRange)
                        .font(.system(size: 12, design: .monospaced))
                    if item.placeStart != nil {
                        Text("·")
                        Text(item.stayCaption)
                            .font(.system(size: 11.5, design: .monospaced))
                    }
                }
                .foregroundStyle(MoMoPalette.muted)
                .accessibilityElement(children: .combine)
                .accessibilityLabel(item.dateCaption)
                .accessibilityIdentifier("lifeIllustration.viewer.caption")

                if let place = item.place, !place.isEmpty {
                    Text(place)
                        .font(.system(size: compact ? 16 : 17, weight: .semibold))
                        .foregroundStyle(MoMoPalette.ink)
                        .lineLimit(1)
                }

                if let previous, let departure = previous.placeEnd, let arrival = item.placeStart,
                   arrival >= departure, let prevPlace = previous.place, !prevPlace.isEmpty, prevPlace != item.place {
                    Text("\(prevPlace) \(previous.clock(departure)) → \(item.clock(arrival))")
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(MoMoPalette.muted.opacity(0.85))
                        .lineLimit(1)
                }
            }

            if let summary = item.summary, !summary.isEmpty {
                Text(summary)
                    .font(.system(size: compact ? 14 : 14.5))
                    .lineSpacing(4.5)
                    .foregroundStyle(MoMoPalette.ink.opacity(0.86))
                    .multilineTextAlignment(.center)
                    .lineLimit(compact ? 3 : 4)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: 380)
                    .accessibilityIdentifier("lifeIllustration.viewer.summary")
            }

            // Symmetrical Liquid Glass action row: [ Share ] [ Fan Spread ] [ Transcript ]
            let shareURL = store.imageURL(for: item, thumbnail: false) ?? store.imageURL(for: item)
            let sideMinWidth: CGFloat = {
                #if os(iOS)
                items.count > 1 ? 78 : 96
                #else
                items.count > 1 ? 68 : 84
                #endif
            }()

            LifeIllustrationGlassContainer(spacing: 10) {
                HStack(spacing: 10) {
                    if let shareURL {
                        ShareLink(item: shareURL) {
                            pillLabel(title: "分享", systemImage: "square.and.arrow.up")
                                .frame(minWidth: sideMinWidth)
                                .lifeIllustrationGlassCapsule(interactive: true)
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel("分享")
                        #if os(macOS)
                        .help("分享贴纸")
                        #endif
                        .accessibilityIdentifier("lifeIllustration.viewer.share")
                    }

                    if items.count > 1 {
                        Button {
                            toggleFan()
                        } label: {
                            pillLabel(
                                title: isFanned ? "收拢叠放" : "轻扇展开",
                                systemImage: isFanned ? "rectangle.stack" : "square.grid.2x2"
                            )
                            .lifeIllustrationGlassCapsule(
                                interactive: true,
                                tint: isFanned ? LifeIllustrationStickerPalette.activeGlassTint(for: colorScheme) : nil
                            )
                        }
                        .buttonStyle(.plain)
                        .accessibilityIdentifier("lifeIllustration.stack.fan")
                    }

                    Button {
                        onShowSource(item)
                    } label: {
                        pillLabel(title: "转录", systemImage: "text.alignleft")
                            .frame(minWidth: sideMinWidth)
                            .lifeIllustrationGlassCapsule(interactive: true)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("查看转录")
                    .accessibilityIdentifier("lifeIllustration.viewer.source")
                }
            }
            .padding(.top, 2)

            // Whisper capsule pagination dots
            if items.count > 1 {
                whisperPaginationDots
            }
        }
        .padding(.horizontal, 28)
        .frame(maxWidth: 520)
        .animation(.snappy(duration: 0.22), value: selection)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("lifeIllustration.viewer.detail")
    }

    private var whisperPaginationDots: some View {
        ScrollViewReader { proxy in
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 6) {
                    ForEach(items) { item in
                        let active = item.id == selection
                        Button {
                            if isFanned {
                                selectFromFan(item)
                            } else {
                                selectDirectly(item)
                            }
                        } label: {
                            Capsule()
                                .fill(active ? MoMoPalette.ink : MoMoPalette.ink.opacity(0.20))
                                .frame(width: active ? 20 : 6, height: 6)
                                .padding(.vertical, 10)
                                .padding(.horizontal, 2)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .id(item.id)
                        .accessibilityLabel(item.dateCaption)
                        .accessibilityAddTraits(active ? [.isSelected] : [])
                        .accessibilityIdentifier("lifeIllustration.viewer.thumb.\(item.id)")
                    }
                }
                .padding(.horizontal, 8)
            }
            .scrollBounceBehavior(.basedOnSize, axes: .horizontal)
            .fixedSize(horizontal: true, vertical: false)
            .frame(maxWidth: 260)
            .onChange(of: selection) { _, newID in
                withAnimation(.snappy(duration: 0.22)) {
                    proxy.scrollTo(newID, anchor: .center)
                }
            }
        }
    }

    #if os(macOS)
    private func macSideNavigationArrows(width: CGFloat) -> some View {
        LifeIllustrationGlassContainer(spacing: 12) {
            HStack {
                Button {
                    stepBy(-1)
                } label: {
                    Image(systemName: "chevron.left")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(MoMoPalette.ink.opacity(0.82))
                        .frame(width: 34, height: 34)
                        .contentShape(Circle())
                        .lifeIllustrationGlassCircle(interactive: true)
                }
                .buttonStyle(.plain)
                .keyboardShortcut(.leftArrow, modifiers: [])
                .help("上一张")
                .accessibilityLabel("上一幅")
                .accessibilityIdentifier("lifeIllustration.viewer.previous")

                Spacer()

                Button {
                    stepBy(1)
                } label: {
                    Image(systemName: "chevron.right")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(MoMoPalette.ink.opacity(0.82))
                        .frame(width: 34, height: 34)
                        .contentShape(Circle())
                        .lifeIllustrationGlassCircle(interactive: true)
                }
                .buttonStyle(.plain)
                .keyboardShortcut(.rightArrow, modifiers: [])
                .help("下一张")
                .accessibilityLabel("下一幅")
                .accessibilityIdentifier("lifeIllustration.viewer.next")
            }
        }
        .padding(.horizontal, max(20, min(64, width * 0.08)))
    }
    #endif

    private func pillLabel(title: LocalizedStringKey, systemImage: String) -> some View {
        HStack(spacing: 5) {
            Image(systemName: systemImage)
                .font(.system(size: 12, weight: .medium))
            Text(title)
                .font(.system(size: 13, weight: .medium))
                .lineLimit(1)
        }
        .foregroundStyle(MoMoPalette.ink)
        .padding(.horizontal, 14)
        .padding(.vertical, 9)
        .contentShape(Capsule())
    }

    @ViewBuilder
    private func lifeIllustrationPillButton(
        title: LocalizedStringKey,
        systemImage: String,
        active: Bool,
        action: @escaping () -> Void
    ) -> some View {
        Button(action: action) {
            pillLabel(title: title, systemImage: systemImage)
                .lifeIllustrationGlassCapsule(
                    interactive: true,
                    tint: active ? LifeIllustrationStickerPalette.activeGlassTint(for: colorScheme) : nil
                )
        }
        .buttonStyle(.plain)
    }

    private func lerp(_ a: CGFloat, _ b: CGFloat, _ t: CGFloat) -> CGFloat {
        a + (b - a) * t
    }

    private func lerp(_ a: Double, _ b: Double, _ t: Double) -> Double {
        a + (b - a) * t
    }
}

/// Standalone sticker viewer wrapper (delegates to the unified peer experience when needed or hosts `LifeIllustrationStickerStage` directly).
struct LifeIllustrationViewer: View {
    let store: LifeIllustrationStore
    let initialID: String
    var referenceDay: String? = nil
    var close: (() -> Void)? = nil
    let showSource: (LifeIllustration) -> Void

    var body: some View {
        LifeIllustrationJourneyMapView(
            store: store,
            initialID: initialID,
            referenceDay: referenceDay,
            close: close,
            showSource: showSource
        )
    }
}

#if os(iOS)
// Strictly vertical downward pan recognizer for quiet top-bar/background pull-to-dismiss.
struct VerticalPullDismissInstaller: UIViewRepresentable {
    let enabled: Bool
    let onDismiss: () -> Void

    func makeCoordinator() -> Coordinator { Coordinator(enabled: enabled, onDismiss: onDismiss) }

    func makeUIView(context: Context) -> PassthroughInstallerView {
        let view = PassthroughInstallerView()
        view.coordinator = context.coordinator
        return view
    }

    func updateUIView(_ uiView: PassthroughInstallerView, context: Context) {
        context.coordinator.enabled = enabled
        context.coordinator.onDismiss = onDismiss
        uiView.attachIfNeeded()
    }

    static func dismantleUIView(_ uiView: PassthroughInstallerView, coordinator: Coordinator) {
        coordinator.enabled = false
        coordinator.recognizer.view?.removeGestureRecognizer(coordinator.recognizer)
    }

    final class PassthroughInstallerView: UIView {
        weak var coordinator: Coordinator?
        override func didMoveToWindow() {
            super.didMoveToWindow()
            attachIfNeeded()
        }
        func attachIfNeeded() {
            guard let coordinator, let host = superview?.superview else { return }
            if coordinator.recognizer.view !== host {
                coordinator.recognizer.view?.removeGestureRecognizer(coordinator.recognizer)
                host.addGestureRecognizer(coordinator.recognizer)
            }
        }
    }

    final class Coordinator: NSObject, UIGestureRecognizerDelegate {
        var enabled: Bool
        var onDismiss: () -> Void
        lazy var recognizer: UIPanGestureRecognizer = {
            let pan = UIPanGestureRecognizer(target: self, action: #selector(handle(_:)))
            pan.cancelsTouchesInView = false
            pan.delegate = self
            return pan
        }()

        init(enabled: Bool, onDismiss: @escaping () -> Void) {
            self.enabled = enabled
            self.onDismiss = onDismiss
        }

        func gestureRecognizerShouldBegin(_ gestureRecognizer: UIGestureRecognizer) -> Bool {
            guard enabled, let pan = gestureRecognizer as? UIPanGestureRecognizer else { return false }
            let location = pan.location(in: pan.view)
            let height = pan.view?.bounds.height ?? 0
            // Only activate from the quiet top chrome zone so dragging stickers in the center never collides with dismiss.
            guard location.y < max(150, height * 0.22) else { return false }
            let v = pan.velocity(in: pan.view)
            return v.y > 0 && abs(v.y) > abs(v.x) * 1.6
        }

        func gestureRecognizer(_ gestureRecognizer: UIGestureRecognizer, shouldRecognizeSimultaneouslyWith otherGestureRecognizer: UIGestureRecognizer) -> Bool {
            true
        }

        @objc private func handle(_ pan: UIPanGestureRecognizer) {
            guard enabled, pan.state == .ended else { return }
            let t = pan.translation(in: pan.view)
            if t.y > 95 && abs(t.y) > abs(t.x) * 1.5 {
                onDismiss()
            }
        }
    }
}
#endif
