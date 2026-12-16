import SwiftUI
import AppKit
import WebKit

@main
struct MoMoAgentMacApp: App {
    static let settingsID = "momo.settings"
    @Environment(\.openWindow) private var openWindow
    @State private var launchSettings = ProcessInfo.processInfo.arguments.contains("--open-settings")
    @State private var model = DesktopModel()
    @State private var companion = DesktopCompanionController()
    var body: some Scene {
        WindowGroup("MoMo Agent", id: "main") {
            Group {
                if model.setupStep == .completed { DesktopRoot(model: model) }
                else { DesktopOnboarding(model: model) }
            }.tint(MoMoPalette.ink).foregroundStyle(MoMoPalette.ink).background(MoMoPalette.sidebar)
                .frame(minWidth: 820, minHeight: 620)
                .background(DesktopCompanionAttachment(model: model, companion: companion))
                .task {
                    let companionController = companion
                    model.onBeforeQuitForUpdate = { [weak companionController] in
                        companionController?.remove()
                    }
                    await model.load()
                    if launchSettings {
                        launchSettings = false
                        openWindow(id: Self.settingsID)
                    }
                    if model.isLivePreviewClient,
                       let idx = ProcessInfo.processInfo.arguments.firstIndex(of: "--snapshot"),
                       ProcessInfo.processInfo.arguments.indices.contains(idx + 1) {
                        let outPath = ProcessInfo.processInfo.arguments[idx + 1]
                        await Self.capturePreviewSnapshot(to: outPath)
                        NSApp.terminate(nil)
                    }
                }
                .onReceive(NotificationCenter.default.publisher(for: NSApplication.willTerminateNotification)) { _ in companion.remove(); model.shutdown() }
        }
        .defaultSize(width: 980, height: 740)
        .windowStyle(.hiddenTitleBar)
        .commands {
            CommandGroup(replacing: .appTermination) {
                if model.status?.agentOnline == true && !model.isLivePreviewClient {
                    Button("关闭桌面界面，保持 Mac 在线") { NSApp.hide(nil) }
                        .keyboardShortcut("q", modifiers: .command)
                    Button("停止 Mac 服务并退出") { NSApp.terminate(nil) }
                } else {
                    Button("退出 MoMo Agent") { NSApp.terminate(nil) }
                        .keyboardShortcut("q", modifiers: .command)
                }
            }
            CommandGroup(replacing: .appSettings) {
                Button("设置…") { openWindow(id: Self.settingsID) }
                    .keyboardShortcut(",", modifiers: .command)
                Divider()
                Button("检查更新…") { model.updater.checkForUpdates(userInitiated: true) }
                    .disabled(model.isLivePreviewClient)
            }
            CommandGroup(after: .sidebar) {
                Button("聊天") { model.selection = "chat" }
                    .keyboardShortcut("1", modifiers: .command)
                    .disabled(model.setupStep != .completed)
                Button("今日") { model.selection = "today" }
                    .keyboardShortcut("2", modifiers: .command)
                    .disabled(model.setupStep != .completed)
                Button("转录") { model.selection = "sources" }
                    .keyboardShortcut("3", modifiers: .command)
                    .disabled(model.setupStep != .completed)
                Button("记忆") { model.selection = "memory" }
                    .keyboardShortcut("4", modifiers: .command)
                    .disabled(model.setupStep != .completed)
            }
            CommandGroup(after: .windowArrangement) {
                Button("显示 MoMo") { companion.show() }.keyboardShortcut("m", modifiers: [.command, .shift])
            }
        }
        Window("设置", id: Self.settingsID) { DesktopSettings(model: model) }
            .defaultSize(width: 820, height: 560)
            .windowResizability(.contentMinSize)
            .windowToolbarStyle(.unified)
    }

    @MainActor
    private static func capturePreviewSnapshot(to path: String) async {
        try? await Task.sleep(for: .seconds(5))
        guard let window = NSApp.windows.first(where: { $0.frame.width > 400 }),
              let content = window.contentView else { return }
        let targetSize = NSSize(width: 1060, height: 752)
        window.setContentSize(targetSize)
        window.appearance = NSAppearance(named: .aqua)
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
        window.layoutIfNeeded()
        window.displayIfNeeded()
        try? await Task.sleep(for: .milliseconds(800))
        let view = content.superview ?? content
        let bounds = view.bounds
        let scale: CGFloat = 2.0
        guard let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: Int((bounds.width * scale).rounded()),
            pixelsHigh: Int((bounds.height * scale).rounded()),
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
            colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0
        ) else { return }
        rep.size = bounds.size
        view.cacheDisplay(in: bounds, to: rep)

        // Composite any visible WKWebView (Chat transcript) cleanly via takeSnapshot.
        func findWebViews(in root: NSView) -> [WKWebView] {
            var out: [WKWebView] = []
            if let w = root as? WKWebView, !w.isHiddenOrHasHiddenAncestor, w.bounds.width > 40, w.bounds.height > 40 {
                out.append(w)
            }
            for sub in root.subviews { out.append(contentsOf: findWebViews(in: sub)) }
            return out
        }
        let webViews = findWebViews(in: view)
        if !webViews.isEmpty, let ctx = NSGraphicsContext(bitmapImageRep: rep) {
            NSGraphicsContext.saveGraphicsState()
            NSGraphicsContext.current = ctx
            for web in webViews {
                let cfg = WKSnapshotConfiguration()
                cfg.rect = web.bounds
                if let img = try? await web.takeSnapshot(configuration: cfg) {
                    let rect = web.convert(web.bounds, to: view)
                    img.draw(in: rect, from: .zero, operation: .sourceOver, fraction: 1.0)
                }
            }
            NSGraphicsContext.restoreGraphicsState()
        }
        if let png = rep.representation(using: .png, properties: [:]) {
            try? png.write(to: URL(fileURLWithPath: path))
        }
    }
}
