import SwiftUI
import MoMoContracts

enum WatchFaceStyle: String, CaseIterable, Identifiable, Sendable {
    case companion
    case atelier
    case horizon

    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .companion: String(localized: "静伴")
        case .atelier: String(localized: "浮印")
        case .horizon: String(localized: "星轨")
        }
    }

    var next: WatchFaceStyle {
        let all = Self.allCases
        guard let index = all.firstIndex(of: self) else { return .companion }
        return all[(index + 1) % all.count]
    }
}

/// Discreet, MoMo-signature watch face shown during active recording when Watch Face Mode is enabled.
/// Zero red recording dot, zero waveform, zero battery clutter; honors Always-On Display (`isLuminanceReduced`)
/// and switches back to the normal capture view via the top-right More (`•••`) menu.
struct WatchFaceView: View {
    let style: WatchFaceStyle
    @Environment(\.isLuminanceReduced) private var isLuminanceReduced
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var isBlinking = false

    var body: some View {
        Group {
            switch style {
            case .companion:
                TimelineView(.everyMinute) { context in
                    companionFace(date: context.date)
                }
            case .atelier:
                if isLuminanceReduced || scenePhase != .active {
                    TimelineView(.everyMinute) { context in
                        atelierFace(date: context.date)
                    }
                } else {
                    TimelineView(.periodic(from: .now, by: 1)) { context in
                        atelierFace(date: context.date)
                    }
                }
            case .horizon:
                if isLuminanceReduced || scenePhase != .active {
                    TimelineView(.everyMinute) { context in
                        horizonFace(date: context.date)
                    }
                } else {
                    TimelineView(.periodic(from: .now, by: 2)) { context in
                        horizonFace(date: context.date)
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(backgroundFill.ignoresSafeArea())
        .accessibilityElement(children: .ignore)
        .accessibilityIdentifier("capture.watchFace")
        .accessibilityLabel(String(localized: "表盘模式"))
        .task(id: blinkLoopKey) {
            isBlinking = false
            guard style == .companion, !isLuminanceReduced, scenePhase == .active, !reduceMotion else { return }
            while !Task.isCancelled {
                do {
                    try await Task.sleep(for: .milliseconds(5_200))
                    isBlinking = true
                    try await Task.sleep(for: .milliseconds(160))
                    isBlinking = false
                } catch {
                    isBlinking = false
                    return
                }
            }
        }
    }

    private var blinkLoopKey: String {
        "\(style.rawValue)-\(isLuminanceReduced)-\(scenePhase == .active)-\(reduceMotion)"
    }

    private var backgroundFill: Color {
        isLuminanceReduced ? .black : Color(.sRGB, red: 11.0 / 255, green: 10.0 / 255, blue: 9.0 / 255)
    }

    // MARK: - 1. 静伴 (Companion): Full Unclipped MoMo + Light Editorial Time, Sleeping Eyes in AOD

    private func companionFace(date: Date) -> some View {
        GeometryReader { geometry in
            let w = geometry.size.width
            let h = geometry.size.height
            let topPad = max(24, h * 0.12)
            let bottomPad = max(12, h * 0.065)
            let availH = max(120, h - topPad - bottomPad)
            let dateFontSize = min(13, max(10.5, w * 0.062))
            let timeFontSize = min(46, max(34, min(w * 0.235, availH * 0.26)))
            let markVisualH = min(88, max(58, min(w * 0.44, availH * 0.43)))
            let midGap = max(8, min(16, availH * 0.08))

            ZStack {
                if !isLuminanceReduced {
                    RadialGradient(
                        colors: [MoMoPalette.ink.opacity(0.065), .clear],
                        center: UnitPoint(x: 0.5, y: 0.72),
                        startRadius: 4,
                        endRadius: w * 0.62
                    )
                    .ignoresSafeArea()
                }

                VStack(spacing: 0) {
                    Spacer(minLength: 2)

                    Text(shortWeekdayDay(date))
                        .font(.system(size: dateFontSize, weight: .regular))
                        .tracking(1.0)
                        .foregroundStyle(MoMoPalette.ink.opacity(isLuminanceReduced ? 0.28 : 0.50))
                        .lineLimit(1)

                    Text(hourMinute(date))
                        .font(.system(size: timeFontSize, weight: .light, design: .default))
                        .monospacedDigit()
                        .tracking(-1.3)
                        .foregroundStyle(MoMoPalette.ink.opacity(isLuminanceReduced ? 0.48 : 0.96))
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)

                    Spacer()
                        .frame(height: midGap)

                    MoMoWatchCharacter(
                        visualHeight: markVisualH,
                        bodyOpacity: isLuminanceReduced ? 0.30 : 0.94,
                        eyeColor: isLuminanceReduced ? .black : Color(.sRGB, red: 16.0 / 255, green: 15.0 / 255, blue: 13.0 / 255),
                        sleeping: isLuminanceReduced,
                        blinking: !isLuminanceReduced && isBlinking
                    )

                    Spacer(minLength: 4)
                }
                .padding(.top, topPad)
                .padding(.bottom, bottomPad)
                .padding(.horizontal, 14)
                .frame(width: w, height: h)
            }
            .frame(width: w, height: h)
        }
        .ignoresSafeArea()
    }

    // MARK: - 2. 浮印 (Atelier): 60-Dot Matrix Dial + Miniature MoMo Crest + Hands

    private func atelierFace(date: Date) -> some View {
        GeometryReader { geometry in
            let w = geometry.size.width
            let h = geometry.size.height
            let dialSize = min(w * 0.89, (h - 32) * 0.94)
            let dialOffsetY = max(4, h * 0.028)
            let components = Calendar.current.dateComponents([.hour, .minute, .second, .day], from: date)
            let hour = Double(components.hour ?? 10)
            let minute = Double(components.minute ?? 10)
            let second = Double(components.second ?? 0)
            let day = components.day ?? 1

            let hourAngle = ((hour.truncatingRemainder(dividingBy: 12)) + minute / 60.0) * 30.0
            let minuteAngle = (minute + (isLuminanceReduced ? 0 : second / 60.0)) * 6.0
            let secondAngle = second * 6.0
            let amber = Color(.sRGB, red: 217.0 / 255, green: 160.0 / 255, blue: 91.0 / 255)

            ZStack {
                Color.black.ignoresSafeArea()

                // 60-dot bezel ring beneath dial emblems and hands
                Canvas { context, size in
                    let center = CGPoint(x: size.width / 2, y: size.height / 2)
                    let radius = min(size.width, size.height) * 0.45

                    for i in 0..<60 {
                        let isHour = i % 5 == 0
                        if isLuminanceReduced && !isHour { continue }
                        let isCardinal = i % 15 == 0
                        let radians = (Double(i) * 6.0 - 90.0) * .pi / 180.0
                        let x = center.x + cos(radians) * radius
                        let y = center.y + sin(radians) * radius
                        let dotRadius: CGFloat = isCardinal ? 2.1 : (isHour ? 1.45 : 0.7)
                        let opacity: Double = isLuminanceReduced
                            ? (isCardinal ? 0.42 : 0.22)
                            : (isCardinal ? 0.92 : (isHour ? 0.60 : 0.22))
                        let rect = CGRect(x: x - dotRadius, y: y - dotRadius, width: dotRadius * 2, height: dotRadius * 2)
                        context.fill(Path(ellipseIn: rect), with: .color(MoMoPalette.ink.opacity(opacity)))
                    }
                }
                .frame(width: dialSize, height: dialSize)

                // Miniature MoMo crest under 12 o'clock (beneath hands like a printed dial emblem)
                MoMoWatchCharacter(
                    visualHeight: max(13, dialSize * 0.095),
                    bodyOpacity: isLuminanceReduced ? 0.28 : 0.72,
                    eyeColor: .black,
                    sleeping: isLuminanceReduced,
                    blinking: false
                )
                .offset(y: -dialSize * 0.235)

                // Minimalist date numeral at 6 o'clock (beneath hands)
                Text("\(day)")
                    .font(.system(size: max(11, dialSize * 0.068), weight: .regular))
                    .monospacedDigit()
                    .foregroundStyle(MoMoPalette.ink.opacity(isLuminanceReduced ? 0.28 : 0.56))
                    .offset(y: dialSize * 0.265)

                // Watch hands & center pivot sweeping cleanly over dial markings
                Canvas { context, size in
                    let center = CGPoint(x: size.width / 2, y: size.height / 2)
                    let radius = min(size.width, size.height) * 0.45

                    // Hour hand
                    drawHand(
                        in: &context,
                        center: center,
                        length: radius * 0.56,
                        tail: 0,
                        angleDegrees: hourAngle,
                        width: 4.0,
                        color: MoMoPalette.ink.opacity(isLuminanceReduced ? 0.48 : 0.95)
                    )

                    // Minute hand
                    drawHand(
                        in: &context,
                        center: center,
                        length: radius * 0.84,
                        tail: 0,
                        angleDegrees: minuteAngle,
                        width: 2.5,
                        color: MoMoPalette.ink.opacity(isLuminanceReduced ? 0.48 : 0.95)
                    )

                    // Second hand (hidden automatically in AOD)
                    if !isLuminanceReduced {
                        drawHand(
                            in: &context,
                            center: center,
                            length: radius * 0.90,
                            tail: radius * 0.16,
                            angleDegrees: secondAngle,
                            width: 1.2,
                            color: amber.opacity(0.92)
                        )
                    }

                    let outerPivot = CGRect(x: center.x - 3.2, y: center.y - 3.2, width: 6.4, height: 6.4)
                    context.fill(
                        Path(ellipseIn: outerPivot),
                        with: .color(isLuminanceReduced ? MoMoPalette.ink.opacity(0.42) : amber)
                    )
                    let innerPivot = CGRect(x: center.x - 1.2, y: center.y - 1.2, width: 2.4, height: 2.4)
                    context.fill(Path(ellipseIn: innerPivot), with: .color(.black))
                }
                .frame(width: dialSize, height: dialSize)
            }
            .offset(y: dialOffsetY)
            .frame(width: w, height: h)
        }
        .ignoresSafeArea()
    }

    private func drawHand(
        in context: inout GraphicsContext,
        center: CGPoint,
        length: CGFloat,
        tail: CGFloat,
        angleDegrees: Double,
        width: CGFloat,
        color: Color
    ) {
        let radians = (angleDegrees - 90.0) * .pi / 180.0
        let dx = cos(radians)
        let dy = sin(radians)
        var path = Path()
        path.move(to: CGPoint(x: center.x - dx * tail, y: center.y - dy * tail))
        path.addLine(to: CGPoint(x: center.x + dx * length, y: center.y + dy * length))
        context.stroke(path, with: .color(color), style: StrokeStyle(lineWidth: width, lineCap: .round))
    }

    // MARK: - 3. 星轨 (Horizon): Ultra-Light Time + Single-Row Serene Dot Matrix

    private func horizonFace(date: Date) -> some View {
        GeometryReader { geometry in
            let w = geometry.size.width
            let h = geometry.size.height
            let topPad = max(24, h * 0.12)
            let bottomPad = max(14, h * 0.075)
            let availH = max(120, h - topPad - bottomPad)
            let timeFontSize = min(48, max(35, min(w * 0.24, availH * 0.27)))
            let tickIndex = Int(date.timeIntervalSinceReferenceDate / 2.0) % 15

            VStack(spacing: 0) {
                Spacer(minLength: 2)

                VStack(spacing: 5) {
                    MoMoWatchCharacter(
                        visualHeight: min(22, max(16, w * 0.105)),
                        bodyOpacity: isLuminanceReduced ? 0.28 : 0.78,
                        eyeColor: backgroundFill,
                        sleeping: isLuminanceReduced,
                        blinking: false
                    )
                    Text(monthDayWeekday(date))
                        .font(.system(size: min(12, max(10, w * 0.058)), weight: .regular))
                        .tracking(1.0)
                        .foregroundStyle(MoMoPalette.ink.opacity(isLuminanceReduced ? 0.24 : 0.48))
                        .lineLimit(1)
                }

                Spacer(minLength: 6)

                Text(hourMinute(date))
                    .font(.system(size: timeFontSize, weight: .ultraLight, design: .default))
                    .monospacedDigit()
                    .tracking(-1.2)
                    .foregroundStyle(MoMoPalette.ink.opacity(isLuminanceReduced ? 0.48 : 0.96))
                    .lineLimit(1)
                    .minimumScaleFactor(0.75)

                Spacer(minLength: 10)

                Canvas { context, size in
                    let count = 15
                    let inset: CGFloat = 3
                    let span = max(1, size.width - inset * 2)
                    let step = span / CGFloat(count - 1)
                    let cy = size.height / 2
                    for idx in 0..<count {
                        let centerDist = abs(Double(idx) - 7.0)
                        let highlight = isLuminanceReduced ? 0.0 : max(0.0, 1.0 - abs(Double(idx - tickIndex)) * 0.38)
                        let opacity = isLuminanceReduced
                            ? max(0.08, 0.16 - centerDist * 0.012)
                            : min(0.92, 0.16 + (1.0 - centerDist / 8.0) * 0.28 + highlight * 0.48)
                        let r: CGFloat = (isLuminanceReduced ? 2.4 : (2.3 + highlight * 1.1)) / 2
                        let cx = inset + CGFloat(idx) * step
                        let rect = CGRect(x: cx - r, y: cy - r, width: r * 2, height: r * 2)
                        context.fill(Path(ellipseIn: rect), with: .color(MoMoPalette.ink.opacity(opacity)))
                    }
                }
                .frame(width: min(w - 30, 158), height: 8)

                Spacer(minLength: 6)
            }
            .padding(.top, topPad)
            .padding(.bottom, bottomPad)
            .padding(.horizontal, 14)
            .frame(width: w, height: h)
        }
        .ignoresSafeArea()
    }

    // MARK: - Date Formatters

    private func hourMinute(_ date: Date) -> String {
        date.formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits))
    }

    private func shortWeekdayDay(_ date: Date) -> String {
        date.formatted(.dateTime.weekday(.abbreviated).day())
    }

    private func monthDayWeekday(_ date: Date) -> String {
        date.formatted(.dateTime.month(.abbreviated).day().weekday(.abbreviated))
    }
}

/// Renders the authentic solid `MoMoWatchMarkSolid` vector silhouette sized by its actual visible
/// character height (trimming the SVG's uniform ~18% transparent viewBox margins) with open,
/// blinking, or sleeping eyes drawn in the exact `(-150, -168, 300, 300)` SVG coordinate space.
private struct MoMoWatchCharacter: View {
    /// Visible silhouette bounds inside `viewBox="-150 -168 300 300"`:
    /// width = 188.22 / 300 (0.6274), height = 192.79 / 300 (0.6426), centered within 0.1%.
    private static let visibleHeightFraction: CGFloat = 192.79 / 300.0
    private static let visibleAspectRatio: CGFloat = 188.22 / 192.79

    let visualHeight: CGFloat
    var bodyColor: Color = MoMoPalette.ink
    let bodyOpacity: Double
    let eyeColor: Color
    let sleeping: Bool
    let blinking: Bool

    var body: some View {
        let svgSize = visualHeight / Self.visibleHeightFraction
        let visualWidth = visualHeight * Self.visibleAspectRatio

        ZStack {
            Image("MoMoWatchMarkSolid")
                .renderingMode(.template)
                .resizable()
                .scaledToFit()
                .frame(width: svgSize, height: svgSize)
                .foregroundStyle(bodyColor.opacity(bodyOpacity))

            Canvas { context, canvasSize in
                let w = canvasSize.width
                let h = canvasSize.height
                let eyeY = h * 0.602
                let centers = [w * 0.391, w * 0.609]

                if sleeping || blinking {
                    let arcSpan = w * 0.068
                    let arcDip = sleeping ? h * 0.032 : h * 0.006
                    let lineWidth = max(1.4, w * 0.022)
                    for centerX in centers {
                        var arc = Path()
                        arc.move(to: CGPoint(x: centerX - arcSpan / 2, y: eyeY))
                        arc.addQuadCurve(
                            to: CGPoint(x: centerX + arcSpan / 2, y: eyeY),
                            control: CGPoint(x: centerX, y: eyeY + arcDip)
                        )
                        context.stroke(
                            arc,
                            with: .color(eyeColor),
                            style: StrokeStyle(lineWidth: lineWidth, lineCap: .round)
                        )
                    }
                } else {
                    // Authentic open capsule eyes matching MoMoWatchMark.svg (`w = 16.8 / 300`, `h = 29.1 / 300`).
                    let eyeW = max(1.5, w * 0.056)
                    let eyeH = max(2.4, h * 0.097)
                    for centerX in centers {
                        let rect = CGRect(
                            x: centerX - eyeW / 2,
                            y: eyeY - eyeH / 2,
                            width: eyeW,
                            height: eyeH
                        )
                        context.fill(
                            Path(roundedRect: rect, cornerRadius: eyeW / 2),
                            with: .color(eyeColor)
                        )
                    }
                }
            }
            .frame(width: svgSize, height: svgSize)
        }
        .frame(width: visualWidth, height: visualHeight)
        .accessibilityHidden(true)
    }
}
