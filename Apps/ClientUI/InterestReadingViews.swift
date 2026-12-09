import ImageIO
import SwiftUI
import MoMoAgentClient
#if os(macOS)
import AppKit
private typealias PlatformImage = NSImage
#else
import UIKit
private typealias PlatformImage = UIImage
#endif

// MARK: - Async Downsampling Image Cache (Zero Main-Thread Disk I/O or Decoding)

private final class InterestReadingImageCache: @unchecked Sendable {
    static let shared = InterestReadingImageCache()
    private let cache: NSCache<NSString, PlatformImage> = {
        let c = NSCache<NSString, PlatformImage>()
        c.countLimit = 24
        c.totalCostLimit = 28 * 1024 * 1024
        return c
    }()

    /// Pure O(1) memory lookup safe to call synchronously from SwiftUI `body` / `init`.
    func cachedImage(for url: URL) -> PlatformImage? {
        cache.object(forKey: url.path as NSString)
    }

    /// Loads, downsamples, and pre-decompresses the image strictly off the main thread.
    func loadImage(for url: URL, maxPixelSize: CGFloat = 800) async -> PlatformImage? {
        let key = url.path as NSString
        if let hit = cache.object(forKey: key) {
            return hit
        }
        let decoded = await Task.detached(priority: .utility) { () -> (PlatformImage, Int)? in
            Self.decodeDownsampled(at: url, maxPixelSize: maxPixelSize)
        }.value
        guard let (image, cost) = decoded else { return nil }
        cache.setObject(image, forKey: key, cost: cost)
        return image
    }

    private nonisolated static func decodeDownsampled(at url: URL, maxPixelSize: CGFloat) -> (PlatformImage, Int)? {
        let sourceOptions: [CFString: Any] = [
            kCGImageSourceShouldCache: false,
        ]
        guard let source = CGImageSourceCreateWithURL(url as CFURL, sourceOptions as CFDictionary) else {
            return nil
        }
        let thumbOptions: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceShouldCacheImmediately: true,
            kCGImageSourceThumbnailMaxPixelSize: maxPixelSize,
        ]
        guard let cgImage = CGImageSourceCreateThumbnailAtIndex(source, 0, thumbOptions as CFDictionary) else {
            return nil
        }
        let byteCost = cgImage.bytesPerRow * cgImage.height
        #if os(macOS)
        let image = NSImage(cgImage: cgImage, size: NSSize(width: cgImage.width, height: cgImage.height))
        return (image, byteCost)
        #else
        let raw = UIImage(cgImage: cgImage)
        let prepared = raw.preparingForDisplay() ?? raw
        return (prepared, byteCost)
        #endif
    }
}

// MARK: - Subtle Neutral Editorial Poster Surfaces (MoMo Light & Dark)

private enum EditorialNeutralPlate {
    static func colors(for seed: String, dark: Bool) -> [Color] {
        var hash: UInt64 = 14695981039346656037
        for byte in seed.utf8 {
            hash ^= UInt64(byte)
            hash &*= 1099511628211
        }
        let variant = Int(hash & 1)
        if dark {
            if variant == 0 {
                return [
                    Color(.sRGB, red: 0.118, green: 0.118, blue: 0.125, opacity: 1),
                    Color(.sRGB, red: 0.102, green: 0.102, blue: 0.110, opacity: 1),
                ]
            } else {
                return [
                    Color(.sRGB, red: 0.133, green: 0.133, blue: 0.145, opacity: 1),
                    Color(.sRGB, red: 0.110, green: 0.110, blue: 0.122, opacity: 1),
                ]
            }
        } else {
            if variant == 0 {
                return [
                    Color(.sRGB, red: 0.965, green: 0.965, blue: 0.961, opacity: 1),
                    Color(.sRGB, red: 0.937, green: 0.937, blue: 0.929, opacity: 1),
                ]
            } else {
                return [
                    Color(.sRGB, red: 0.949, green: 0.949, blue: 0.945, opacity: 1),
                    Color(.sRGB, red: 0.918, green: 0.918, blue: 0.933, opacity: 1),
                ]
            }
        }
    }
}

// MARK: - Main Section View ("与你关心有关")

struct InterestReadingSectionView: View, Equatable {
    let items: [InterestReadingItem]
    let store: InterestReadingStore
    var showsRefresh: Bool = true
    var showsRefreshWhenEmpty: Bool = true
    var isGenerating: Bool = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    nonisolated static func == (lhs: InterestReadingSectionView, rhs: InterestReadingSectionView) -> Bool {
        lhs.items == rhs.items
            && lhs.showsRefresh == rhs.showsRefresh
            && lhs.showsRefreshWhenEmpty == rhs.showsRefreshWhenEmpty
            && lhs.isGenerating == rhs.isGenerating
    }

    init(
        store: InterestReadingStore,
        items: [InterestReadingItem]? = nil,
        showsRefresh: Bool = true,
        showsRefreshWhenEmpty: Bool = true,
        showsTopDivider: Bool = true
    ) {
        self.store = store
        self.items = items ?? store.items
        self.showsRefresh = showsRefresh
        self.showsRefreshWhenEmpty = showsRefreshWhenEmpty
        self.isGenerating = store.isGenerating
        _ = showsTopDivider
    }

    private var shouldRender: Bool {
        !items.isEmpty || isGenerating || showsRefreshWhenEmpty
    }

    var body: some View {
        if shouldRender {
            VStack(alignment: .leading, spacing: sectionSpacing) {
                VStack(alignment: .leading, spacing: 10) {
                    HStack(alignment: .center, spacing: 8) {
                        Text("与你关心有关")
                            #if os(iOS)
                            .font(.system(size: 14, weight: .medium))
                            #else
                            .font(.system(size: 13.5, weight: .medium))
                            #endif
                            .foregroundStyle(MoMoPalette.muted)

                        Spacer(minLength: 8)

                        if showsRefresh && store.isConfigured {
                            InterestReadingRefreshButton(store: store, hasItems: !items.isEmpty)
                        }
                    }
                    .frame(minHeight: 18)

                    Rectangle()
                        .fill(MoMoPalette.borderSubtle)
                        .frame(height: 0.5)
                        .accessibilityHidden(true)
                }

                if items.isEmpty {
                    if isGenerating {
                        HStack(spacing: 10) {
                            ProgressView()
                                .controlSize(.small)
                            Text("正在结合你近期的录音、日志与关心线索挑选延伸阅读…")
                                #if os(iOS)
                                .font(.system(size: 14))
                                #else
                                .font(.system(size: 13))
                                #endif
                                .foregroundStyle(MoMoPalette.muted)
                        }
                        .padding(.vertical, 8)
                    } else if showsRefreshWhenEmpty {
                        Text(store.hasLoaded ? String(localized: "今天暂时没有足够匹配的精选文章，或已被全部收起。") : String(localized: "点击右上角「发现阅读」，MoMo 会结合你近期的真实脉络挑选 2–4 篇延伸阅读。"))
                            #if os(iOS)
                            .font(.system(size: 14))
                            .lineSpacing(4)
                            #else
                            .font(.system(size: 13))
                            .lineSpacing(3.5)
                            #endif
                            .foregroundStyle(MoMoPalette.muted)
                            .fixedSize(horizontal: false, vertical: true)
                            .padding(.vertical, 6)
                    }
                } else {
                    #if os(macOS)
                    LazyVGrid(
                        columns: items.count == 1
                            ? [GridItem(.flexible(), alignment: .top)]
                            : [
                                GridItem(.flexible(), spacing: 36, alignment: .top),
                                GridItem(.flexible(), alignment: .top),
                            ],
                        alignment: .leading,
                        spacing: 32
                    ) {
                    ForEach(items) { item in
                        InterestReadingCardHost(item: item, store: store)
                    }
                    }
                    #else
                    VStack(alignment: .leading, spacing: 34) {
                        ForEach(items) { item in
                            InterestReadingCardHost(item: item, store: store)
                        }
                    }
                    #endif
                }
            }
            .animation(reduceMotion ? nil : .easeOut(duration: 0.2), value: items.map(\.id))
            .accessibilityIdentifier("briefing.interestReading.section")
        }
    }

    private var sectionSpacing: CGFloat {
        #if os(iOS)
        return 22
        #else
        return 24
        #endif
    }
}

/// Leaf button isolating `store.isRefreshing` from `TodayEditionPageView` and `InterestReadingSectionView`.
private struct InterestReadingRefreshButton: View {
    let store: InterestReadingStore
    let hasItems: Bool

    var body: some View {
        let isGenerating = store.isGenerating
        let isBusy = isGenerating || store.isRefreshing
        Button {
            Task { await store.triggerServerRefresh() }
        } label: {
            HStack(spacing: 5) {
                if isBusy {
                    ProgressView()
                        .controlSize(.mini)
                        .scaleEffect(0.75)
                        .frame(width: 12, height: 12)
                }
                Text(isGenerating ? String(localized: "策展中…") : (hasItems ? String(localized: "换一批") : String(localized: "发现阅读")))
                    .font(.system(size: 12, weight: .regular))
                    .foregroundStyle(MoMoPalette.muted)
            }
            .frame(height: 18)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(isBusy)
        .help("根据最新脉络重新发现延伸阅读")
        .accessibilityIdentifier("briefing.interestReading.refresh")
    }
}

/// Leaf host isolating each card's per-filename cover image slot from `InterestReadingSectionView`
/// so a single arriving cover photo only updates that card without re-evaluating sibling cards.
private struct InterestReadingCardHost: View {
    let item: InterestReadingItem
    let store: InterestReadingStore

    var body: some View {
        InterestReadingCardView(
            item: item,
            coverURL: store.coverImageURL(for: item),
            onOpen: { store.markOpened(item) },
            onDismiss: { store.dismiss(item) }
        )
        .equatable()
    }
}

// MARK: - Editorial Reading Card (Flat 16:10 Plate, Async Downsampled Image, Zero Shadows)

struct InterestReadingCardView: View, Equatable {
    let item: InterestReadingItem
    let coverURL: URL?
    let onOpen: () -> Void
    let onDismiss: () -> Void

    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.openURL) private var openURL
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var loadedImage: PlatformImage?
    @State private var isHovered = false

    nonisolated static func == (lhs: InterestReadingCardView, rhs: InterestReadingCardView) -> Bool {
        lhs.item == rhs.item && lhs.coverURL == rhs.coverURL
    }

    init(
        item: InterestReadingItem,
        coverURL: URL?,
        onOpen: @escaping () -> Void,
        onDismiss: @escaping () -> Void
    ) {
        self.item = item
        self.coverURL = coverURL
        self.onOpen = onOpen
        self.onDismiss = onDismiss
        let cached = coverURL.flatMap { InterestReadingImageCache.shared.cachedImage(for: $0) }
        _loadedImage = State(initialValue: cached)
    }

    private var isDark: Bool { colorScheme == .dark }
    private var hasCoverPhoto: Bool { loadedImage != nil }

    private var metadataLine: String {
        var parts: [String] = []
        if !item.source.isEmpty {
            parts.append(item.source)
        }
        if let mins = item.minutes, mins > 0 {
            parts.append(String(localized: "\(mins) 分钟"))
        }
        if item.opened {
            parts.append(String(localized: "已读"))
        }
        return parts.joined(separator: " · ")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ZStack(alignment: .topTrailing) {
                Button {
                    openCard()
                } label: {
                    cardVisual
                        .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
                        .overlay {
                            RoundedRectangle(cornerRadius: 6, style: .continuous)
                                .strokeBorder(MoMoPalette.borderSubtle, lineWidth: 0.5)
                        }
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("briefing.interestReading.card.\(item.id)")
                .accessibilityLabel("\(item.hook)，\(item.source)")
                .accessibilityHint(item.reason)

                Button {
                    withAnimation(reduceMotion ? nil : .easeOut(duration: 0.18)) {
                        onDismiss()
                    }
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 9.5, weight: .semibold))
                        .foregroundStyle(hasCoverPhoto ? Color.white.opacity(0.92) : MoMoPalette.muted)
                        .frame(width: 24, height: 24)
                        .background(
                            Circle()
                                .fill(hasCoverPhoto ? Color.black.opacity(0.38) : MoMoPalette.paper.opacity(0.86))
                        )
                        #if os(macOS)
                        .frame(width: 28, height: 28)
                        .opacity(isHovered ? 0.94 : 0.0)
                        .animation(reduceMotion ? nil : .easeOut(duration: 0.14), value: isHovered)
                        #else
                        .frame(width: 36, height: 36)
                        .opacity(0.72)
                        #endif
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .padding(6)
                .help("不感兴趣，以后少推类似内容")
                .accessibilityLabel("关闭推荐：\(item.title)")
                .accessibilityIdentifier("briefing.interestReading.dismiss.\(item.id)")
            }
            .padding(.bottom, 14)

            Button {
                openCard()
            } label: {
                VStack(alignment: .leading, spacing: 0) {
                    Text(hasCoverPhoto ? item.hook : item.title)
                        #if os(iOS)
                        .font(.system(size: 16, weight: .medium))
                        .lineSpacing(3.5)
                        #else
                        .font(.system(size: 15, weight: .medium))
                        .lineSpacing(3)
                        #endif
                        .foregroundStyle(MoMoPalette.ink)
                        .opacity(isHovered ? 0.78 : 1.0)
                        .lineLimit(2, reservesSpace: true)
                        .fixedSize(horizontal: false, vertical: true)

                    if !item.reason.isEmpty {
                        Text(item.reason)
                            #if os(iOS)
                            .font(.system(size: 13.5, weight: .regular))
                            .lineSpacing(4.5)
                            #else
                            .font(.system(size: 13, weight: .regular))
                            .lineSpacing(4)
                            #endif
                            .foregroundStyle(MoMoPalette.muted)
                            .lineLimit(3)
                            .fixedSize(horizontal: false, vertical: true)
                            .padding(.top, 6)
                    }

                    if !metadataLine.isEmpty {
                        Text(metadataLine)
                            .font(.system(size: 11.5, weight: .regular))
                            .foregroundStyle(MoMoPalette.muted.opacity(0.68))
                            .lineLimit(1)
                            .padding(.top, 8)
                    }
                }
                .multilineTextAlignment(.leading)
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .task(id: coverURL) {
            guard let url = coverURL else {
                loadedImage = nil
                return
            }
            if let hit = InterestReadingImageCache.shared.cachedImage(for: url) {
                loadedImage = hit
                return
            }
            let decoded = await InterestReadingImageCache.shared.loadImage(for: url, maxPixelSize: 800)
            guard !Task.isCancelled else { return }
            loadedImage = decoded
        }
        #if os(macOS)
        .onHover { hovering in
            guard hovering != isHovered else { return }
            isHovered = hovering
            if hovering {
                NSCursor.pointingHand.push()
            } else {
                NSCursor.pop()
            }
        }
        .onDisappear {
            if isHovered {
                isHovered = false
                NSCursor.pop()
            }
        }
        .help(item.title)
        #endif
    }

    @ViewBuilder
    private var cardVisual: some View {
        // Fixed 16:10 editorial plate matching v5 layout.
        Color.clear
            .aspectRatio(1.6, contentMode: .fit)
            .overlay {
                if let platformImage = loadedImage {
                    #if os(macOS)
                    Image(nsImage: platformImage)
                        .resizable()
                        .scaledToFill()
                    #else
                    Image(uiImage: platformImage)
                        .resizable()
                        .scaledToFill()
                    #endif
                } else {
                    editorialPoster
                }
            }
            .clipped()
    }

    private var editorialPoster: some View {
        let colors = EditorialNeutralPlate.colors(for: item.topicSlug.isEmpty ? item.id : item.topicSlug, dark: isDark)
        return ZStack(alignment: .leading) {
            LinearGradient(
                colors: colors,
                startPoint: .topLeading,
                endPoint: .bottomTrailing
            )

            Text(item.hook)
                #if os(iOS)
                .font(.system(size: 20.5, weight: .regular, design: .serif))
                .tracking(0.4)
                .lineSpacing(6)
                #else
                .font(.system(size: 19.5, weight: .regular, design: .serif))
                .tracking(0.4)
                .lineSpacing(5.5)
                #endif
                .foregroundStyle(MoMoPalette.ink)
                .lineLimit(3)
                .minimumScaleFactor(0.78)
                .multilineTextAlignment(.leading)
                .padding(.horizontal, 24)
                .padding(.vertical, 20)
        }
    }

    private func openCard() {
        onOpen()
        guard let url = item.directURL else { return }
        #if os(macOS)
        NSWorkspace.shared.open(url)
        #else
        openURL(url)
        #endif
    }
}
