import SwiftUI

extension View {
    #if os(iOS)
    func phonePageSurface(
        background: Color = MoMoPalette.canvas,
        titleDisplayMode: NavigationBarItem.TitleDisplayMode = .inline
    ) -> some View {
        phoneText(.body)
            .foregroundStyle(MoMoPalette.ink)
            .tint(MoMoPalette.ink)
            .background(background)
            .phoneSoftTopEdge()
            .navigationBarTitleDisplayMode(titleDisplayMode)
    }
    #else
    func phonePageSurface(background: Color = MoMoPalette.canvas) -> some View {
        phoneText(.body)
            .foregroundStyle(MoMoPalette.ink)
            .tint(MoMoPalette.ink)
            .background(background)
            .phoneSoftTopEdge()
    }
    #endif
}

// Keep the top transition consistent across native phone reading and settings pages.
extension View {
    @ViewBuilder func phoneSoftTopEdge() -> some View {
        #if os(iOS)
        if #available(iOS 26, *) {
            scrollEdgeEffectStyle(.soft, for: .top)
        } else {
            self
        }
        #else
        self
        #endif
    }
}

extension View {
    @ViewBuilder func phoneScrollHeader<Header: View>(@ViewBuilder _ header: () -> Header) -> some View {
        #if os(iOS)
        if #available(iOS 26, *) {
            safeAreaBar(edge: .top, spacing: 0, content: header)
                .scrollEdgeEffectStyle(.soft, for: .top)
        } else {
            VStack(spacing: 0) { header(); self }
        }
        #else
        VStack(spacing: 0) { header(); self }
        #endif
    }
}

#if os(iOS)
/// Extend drawing under the custom bar and report the inset needed for the first chat message.
/// Tracks only top-edge `minY` deltas via `onGeometryChange` so keyboard open/close height changes
/// never re-evaluate the chat transcript on every animation frame.
struct PhoneHeaderViewport<Content: View>: View {
    @ViewBuilder var content: (CGFloat) -> Content
    @State private var visibleMinY: CGFloat = 0
    @State private var drawingMinY: CGFloat = 0

    var body: some View {
        if #available(iOS 26, *) {
            Color.clear
                .onGeometryChange(for: CGFloat.self) { $0.frame(in: .global).minY } action: { value in
                    if abs(visibleMinY - value) > 0.5 { visibleMinY = value }
                }
                .overlay {
                    content(max(0, visibleMinY - drawingMinY))
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        // Measure inside `ignoresSafeArea` so `drawingMinY` reflects the expanded top
                        // edge under the status bar & `safeAreaBar`; placing `onGeometryChange` outside
                        // `ignoresSafeArea` reads the safe-area-clamped frame (`drawingMinY == visibleMinY`)
                        // and collapses `headerInset` to 0.
                        .onGeometryChange(for: CGFloat.self) { $0.frame(in: .global).minY } action: { value in
                            if abs(drawingMinY - value) > 0.5 { drawingMinY = value }
                        }
                        .ignoresSafeArea(.container, edges: .top)
                }
        } else {
            content(0)
        }
    }
}
#endif
