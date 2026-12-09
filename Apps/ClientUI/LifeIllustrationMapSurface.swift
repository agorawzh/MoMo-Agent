import CoreGraphics
import MapKit
import MoMoAgentClient
import SwiftUI
#if os(iOS)
import UIKit
private typealias JourneyMapRepresentable = UIViewRepresentable
fileprivate typealias JourneyNativeView = UIView
private typealias JourneyNativeFont = UIFont
private typealias JourneyNativeColor = UIColor
#else
import AppKit
private typealias JourneyMapRepresentable = NSViewRepresentable
fileprivate typealias JourneyNativeView = NSView
private typealias JourneyNativeFont = NSFont
private typealias JourneyNativeColor = NSColor
#endif

struct LifeIllustrationMapSurface: JourneyMapRepresentable {
    let stops: [IllustrationJourneyStop]
    let legs: [IllustrationJourneyLeg]
    var placeTitles: [String: String] = [:]
    var isDark: Bool = false
    var command: JourneyMapCommand? = nil
    var featuredItem: LifeIllustration? = nil
    var artworkURLs: [String: URL] = [:]
    var cameraInsets: EdgeInsets? = nil
    var onSelectStop: (IllustrationJourneyStop) -> Void = { _ in }
    let project: (JourneyProjection) -> Void

    func makeCoordinator() -> Coordinator { Coordinator(parent: self) }

    private func makeMap(coordinator: Coordinator) -> JourneyMapView {
        let map = JourneyMapPool.shared.acquire()
        map.delegate = coordinator
        map.cameraDidInteract = { [weak coordinator] in coordinator?.cameraDidInteract() }
        map.didLayout = { [weak coordinator, weak map] in
            guard let coordinator, let map else { return }
            coordinator.layout(map)
        }
        return map
    }

    #if os(iOS)
    func makeUIView(context: Context) -> JourneyMapView { makeMap(coordinator: context.coordinator) }
    func updateUIView(_ view: JourneyMapView, context: Context) { context.coordinator.update(self, map: view) }
    static func dismantleUIView(_ view: JourneyMapView, coordinator: Coordinator) {
        view.stopDisplayLink()
        coordinator.cancel()
        JourneyMapPool.shared.release(view)
    }
    #else
    func makeNSView(context: Context) -> JourneyMapView { makeMap(coordinator: context.coordinator) }
    func updateNSView(_ view: JourneyMapView, context: Context) { context.coordinator.update(self, map: view) }
    static func dismantleNSView(_ view: JourneyMapView, coordinator: Coordinator) {
        coordinator.cancel()
        JourneyMapPool.shared.release(view)
    }
    #endif

    /// Reuses a single warm MKMapView across viewer opens so VectorKit Metal pipelines
    /// and cached vector tiles stay hot instead of cold-booting on every tap.
    @MainActor final class JourneyMapPool {
        static let shared = JourneyMapPool()
        private var warmMap: JourneyMapView?
        #if os(iOS)
        private var memoryWarningObserver: NSObjectProtocol?
        #endif

        private init() {
            #if os(iOS)
            memoryWarningObserver = NotificationCenter.default.addObserver(
                forName: UIApplication.didReceiveMemoryWarningNotification,
                object: nil,
                queue: .main
            ) { [weak self] _ in
                Task { @MainActor in
                    self?.warmMap = nil
                }
            }
            #endif
        }

        func acquire() -> JourneyMapView {
            if let existing = warmMap {
                warmMap = nil
                existing.removeOverlays(existing.overlays)
                let removable = existing.annotations.filter { !($0 is MKUserLocation) }
                if !removable.isEmpty { existing.removeAnnotations(removable) }
                existing.decorationView.update(pinFrames: [], legBadges: [], isDark: false)
                return existing
            }
            let map = JourneyMapView()
            let configuration = MKStandardMapConfiguration(elevationStyle: .flat, emphasisStyle: .muted)
            configuration.pointOfInterestFilter = .excludingAll
            configuration.showsTraffic = false
            map.preferredConfiguration = configuration
            map.showsBuildings = true
            map.showsCompass = false
            map.showsScale = false
            map.isZoomEnabled = true
            map.isScrollEnabled = true
            map.isRotateEnabled = false
            map.isPitchEnabled = false
            map.register(JourneyStickerAnnotationView.self, forAnnotationViewWithReuseIdentifier: JourneyStickerAnnotationView.reuseID)
            map.setupDecorationOverlay()
            return map
        }

        func release(_ map: JourneyMapView) {
            map.delegate = nil
            map.didLayout = nil
            map.cameraDidInteract = nil
            map.removeOverlays(map.overlays)
            let removable = map.annotations.filter { !($0 is MKUserLocation) }
            if !removable.isEmpty { map.removeAnnotations(removable) }
            map.decorationView.update(pinFrames: [], legBadges: [], isDark: false)
            if warmMap == nil {
                warmMap = map
            }
        }
    }

    final class JourneyMapView: MKMapView {
        var didLayout: (() -> Void)?
        var cameraDidInteract: (() -> Void)?
        var lastRenderedGeometryKey: String?
        fileprivate let decorationView = JourneyScreenDecorationView()
        #if os(iOS)
        private var displayLink: CADisplayLink?
        @MainActor private final class DisplayLinkProxy {
            weak var target: JourneyMapView?
            init(target: JourneyMapView) { self.target = target }
            @objc func tick() { target?.didLayout?() }
        }
        #endif

        var hasActiveCameraGesture: Bool { Self.hasActiveGesture(in: self) }

        func setupDecorationOverlay() {
            decorationView.frame = bounds
            #if os(iOS)
            decorationView.backgroundColor = .clear
            decorationView.isOpaque = false
            decorationView.isUserInteractionEnabled = false
            decorationView.contentMode = .redraw
            decorationView.autoresizingMask = [.flexibleWidth, .flexibleHeight]
            #else
            decorationView.wantsLayer = true
            decorationView.layer?.backgroundColor = CGColor.clear
            decorationView.autoresizingMask = [.width, .height]
            #endif
            addSubview(decorationView)
        }

        private static func hasActiveGesture(in view: JourneyNativeView) -> Bool {
            #if os(iOS)
            let gestures = view.gestureRecognizers ?? []
            #else
            let gestures = view.gestureRecognizers
            #endif
            return gestures.contains { $0.state == .began || $0.state == .changed }
                || view.subviews.contains { hasActiveGesture(in: $0) }
        }

        #if os(iOS)
        func startDisplayLinkIfNeeded() {
            guard displayLink == nil, window != nil else { return }
            let link = CADisplayLink(target: DisplayLinkProxy(target: self), selector: #selector(DisplayLinkProxy.tick))
            link.preferredFrameRateRange = CAFrameRateRange(minimum: 60, maximum: 120, preferred: 120)
            link.add(to: .main, forMode: .common)
            displayLink = link
        }

        func stopDisplayLink() {
            displayLink?.invalidate()
            displayLink = nil
        }

        override func didMoveToWindow() {
            super.didMoveToWindow()
            if window == nil { stopDisplayLink() }
        }

        override func layoutSubviews() {
            super.layoutSubviews()
            if decorationView.frame != bounds { decorationView.frame = bounds }
            if subviews.last !== decorationView { bringSubviewToFront(decorationView) }
            didLayout?()
        }
        #else
        override func layout() {
            super.layout()
            if decorationView.frame != bounds { decorationView.frame = bounds }
            didLayout?()
        }

        override func scrollWheel(with event: NSEvent) {
            // AppKit wheel scrolling can move MapKit without an active gesture recognizer.
            cameraDidInteract?()
            super.scrollWheel(with: event)
        }
        #endif
    }

    @MainActor final class Coordinator: NSObject, MKMapViewDelegate {
        var parent: LifeIllustrationMapSurface
        private var stopGeometrySignature = ""
        private var routeSignature = ""
        private var lastOverlaySignature = ""
        private var lastCommandID: Int?
        private var size = CGSize.zero
        private var cameraCustomized = false
        private var cameraMoving = false
        private var lastPublishedProjection: JourneyProjection?
        private var isUpdating = false
        private var fitted: [String: [CLLocationCoordinate2D]] = [:]
        private var renderedLegs: [RenderedRouteLeg] = []
        private var routeOverlay: JourneyRouteOverlay?
        private weak var routeRenderer: JourneyRouteRenderer?
        private weak var currentMap: MKMapView?
        private var stopAnnotations: [String: JourneyStopAnnotation] = [:]
        private var lastRenderedLatitudeDelta: Double = 0
        private var pendingMapSelectToIgnore: (stopID: String, time: TimeInterval)?
        private var task: Task<Void, Never>?
        private var fallbackRevealTask: Task<Void, Never>?
        private var graceTask: Task<Void, Never>?
        private var tilesGraceTask: Task<Void, Never>?
        private var projectionTask: Task<Void, Never>?
        private var tilesLoaded = false
        private var routesResolved = false
        private var showFallbackForUnresolved = true
        private var mapFailed = false

        init(parent: LifeIllustrationMapSurface) { self.parent = parent }

        func cameraDidInteract() { cameraCustomized = true }

        func cancel() {
            task?.cancel()
            fallbackRevealTask?.cancel()
            graceTask?.cancel()
            tilesGraceTask?.cancel()
            projectionTask?.cancel()
        }

        func update(_ parent: LifeIllustrationMapSurface, map: MKMapView) {
            isUpdating = true
            defer { isUpdating = false }
            self.parent = parent
            self.currentMap = map

            let nextStopGeometry = parent.stops.compactMap { stop -> String? in
                guard let c = stop.coordinate else { return nil }
                return "\(stop.id):\(Int((c.latitude * 10_000).rounded())),\(Int((c.longitude * 10_000).rounded()))"
            }.joined(separator: "|")
            let nextRouteSignature = parent.legs.map { leg in
                "\(leg.id):\(JourneyRoadRoutePlanner.cacheKey(for: leg.coordinates))"
            }.joined(separator: "|")

            let stopGeometryChanged = self.stopGeometrySignature != nextStopGeometry
            let routeChanged = self.routeSignature != nextRouteSignature

            if stopGeometryChanged {
                self.stopGeometrySignature = nextStopGeometry
                lastPublishedProjection = nil
                size = .zero
                // If reusing a warm MKMapView already showing this day's tiles, skip the spinner immediately.
                if let journeyMap = map as? JourneyMapView, journeyMap.lastRenderedGeometryKey == nextStopGeometry {
                    tilesLoaded = true
                } else {
                    tilesLoaded = false
                    tilesGraceTask?.cancel()
                    tilesGraceTask = Task { [weak self] in
                        try? await Task.sleep(for: .milliseconds(1600))
                        guard let self, !Task.isCancelled, !self.tilesLoaded else { return }
                        self.tilesLoaded = true
                        self.publishMapState()
                    }
                }
            }

            if routeChanged {
                task?.cancel()
                fallbackRevealTask?.cancel()
                graceTask?.cancel()
                self.routeSignature = nextRouteSignature
                if !cameraCustomized {
                    size = .zero
                }

                // Synchronously hydrate already-snapped legs (and skip recently failed legs) so frame 0 renders immediately.
                var nextFitted: [String: [CLLocationCoordinate2D]] = [:]
                var unresolvedLegs: [IllustrationJourneyLeg] = []
                for leg in parent.legs {
                    if let cached = JourneyRoadRouteCache.shared.cached(for: leg) {
                        nextFitted[leg.id] = cached
                    } else if let existing = fitted[leg.id] {
                        nextFitted[leg.id] = existing
                    } else if !JourneyRoadRouteCache.shared.isKnownUnsnappable(for: leg) {
                        unresolvedLegs.append(leg)
                    }
                }
                fitted = nextFitted

                if unresolvedLegs.isEmpty {
                    routesResolved = true
                    showFallbackForUnresolved = true
                    rebuildRouteOverlay(on: map, force: true)
                    syncAnnotations(on: map)
                    layout(map)
                    publishMapState()
                } else {
                    // Hold synthetic fallback curves briefly (~0.9s) while parallel MKDirections finishes,
                    // preventing the jarring "fake wavy curve -> delayed snap to road" flash on first visit.
                    routesResolved = false
                    showFallbackForUnresolved = false
                    rebuildRouteOverlay(on: map, force: true)
                    syncAnnotations(on: map)
                    layout(map)
                    publishMapState()

                    fallbackRevealTask = Task { [weak self, weak map] in
                        try? await Task.sleep(for: .milliseconds(900))
                        guard let self, !Task.isCancelled, !self.showFallbackForUnresolved else { return }
                        self.showFallbackForUnresolved = true
                        if let map {
                            self.rebuildRouteOverlay(on: map, force: true)
                            self.syncDecorations(on: map)
                        }
                    }

                    graceTask = Task { [weak self] in
                        try? await Task.sleep(for: .seconds(2.2))
                        guard let self, !Task.isCancelled, !self.routesResolved else { return }
                        self.routesResolved = true
                        self.publishMapState()
                    }

                    let expectedSignature = nextRouteSignature
                    task = Task { [weak self] in
                        guard let self else { return }
                        let resolved = await JourneyRoadRouteCache.shared.resolveMissing(
                            legs: unresolvedLegs,
                            maxConcurrency: 4
                        ) { legID, coords in
                            await MainActor.run { [weak self] in
                                guard let self, !Task.isCancelled, self.routeSignature == expectedSignature else { return }
                                if let coords {
                                    self.fitted[legID] = coords
                                }
                                if self.showFallbackForUnresolved, let activeMap = self.currentMap {
                                    self.rebuildRouteOverlay(on: activeMap, force: true)
                                    self.syncDecorations(on: activeMap)
                                }
                            }
                        }
                        guard !Task.isCancelled, self.routeSignature == expectedSignature else { return }
                        for (legID, coords) in resolved {
                            self.fitted[legID] = coords
                        }
                        self.fallbackRevealTask?.cancel()
                        self.graceTask?.cancel()
                        self.showFallbackForUnresolved = true
                        self.routesResolved = true
                        if let activeMap = self.currentMap {
                            self.rebuildRouteOverlay(on: activeMap, force: true)
                            self.syncDecorations(on: activeMap)
                            self.publishMapState()
                        }
                    }
                }
            } else {
                rebuildRouteOverlay(on: map, force: false)
                let annotationsChanged = syncAnnotations(on: map)
                if stopGeometryChanged {
                    layout(map)
                } else if annotationsChanged || !renderedLegs.isEmpty {
                    syncDecorations(on: map)
                }
            }
            if let command = parent.command, command.id != lastCommandID {
                lastCommandID = command.id
                apply(command.action, to: map)
            }
        }

        private func rebuildRouteOverlay(on map: MKMapView, force: Bool) {
            let legSig = parent.legs.map { "\($0.id):\(fitted[$0.id]?.count ?? -1):\($0.timeCaption ?? "")" }.joined(separator: "|")
                + "|fb:\(showFallbackForUnresolved ? 1 : 0)|dark:\(parent.isDark)"
            guard force || legSig != lastOverlaySignature else { return }
            lastOverlaySignature = legSig

            var nextLegs: [RenderedRouteLeg] = []
            nextLegs.reserveCapacity(parent.legs.count)
            for (index, leg) in parent.legs.enumerated() {
                let roadCoords = fitted[leg.id]
                if roadCoords == nil && !showFallbackForUnresolved {
                    continue
                }
                let worldPoints = journeyWorldCurvePoints(
                    roadCoords ?? leg.coordinates,
                    isRoadFitted: roadCoords != nil,
                    seed: index
                )
                guard worldPoints.count >= 2 else { continue }
                let chevron = journeyWorldRouteSample(worldPoints, fraction: 0.52)
                let badgeFractions: [Double] = [0.48, 0.36, 0.64, 0.25, 0.75, 0.18, 0.82]
                let badgeSamples = leg.timeCaption != nil
                    ? badgeFractions.compactMap { journeyWorldRouteSample(worldPoints, fraction: $0) }
                    : []
                nextLegs.append(
                    RenderedRouteLeg(
                        id: leg.id,
                        timeCaption: leg.timeCaption,
                        points: worldPoints,
                        chevronSample: chevron,
                        badgeSamples: badgeSamples
                    )
                )
            }
            renderedLegs = nextLegs
            if let existing = routeOverlay {
                map.removeOverlay(existing)
                routeOverlay = nil
                routeRenderer = nil
            }
            guard !nextLegs.isEmpty else { return }
            let overlay = JourneyRouteOverlay(legs: nextLegs, isDark: parent.isDark)
            routeOverlay = overlay
            lastRenderedLatitudeDelta = map.region.span.latitudeDelta
            map.addOverlay(overlay, level: .aboveLabels)
        }

        @discardableResult
        private func syncAnnotations(on map: MKMapView) -> Bool {
            let locatedStops = parent.stops.compactMap { stop in
                stop.coordinate.map { (stop, $0) }
            }
            let validIDs = Set(locatedStops.map { $0.0.id })
            let removed = stopAnnotations.filter { !validIDs.contains($0.key) }
            var changed = false
            if !removed.isEmpty {
                map.removeAnnotations(Array(removed.values))
                for key in removed.keys { stopAnnotations.removeValue(forKey: key) }
                changed = true
            }
            var toAdd: [JourneyStopAnnotation] = []
            for (stop, coord) in locatedStops {
                let label = parent.placeTitles[stop.id] ?? stop.place ?? stop.stayCaption
                let selection = parent.featuredItem.flatMap { stop.contains(id: $0.id) ? $0 : nil }
                let featured = selection != nil
                let artwork = parent.artworkURLs[(selection ?? stop.primary).id]
                if let existing = stopAnnotations[stop.id] {
                    if existing.coordinate.latitude != coord.latitude || existing.coordinate.longitude != coord.longitude {
                        existing.coordinate = coord
                        changed = true
                    }
                    let appearanceChanged = existing.isDark != parent.isDark || existing.labelText != label
                        || existing.featured != featured || existing.artwork != artwork
                    if appearanceChanged {
                        existing.featured = featured
                        existing.artwork = artwork
                        existing.isDark = parent.isDark
                        existing.labelText = label
                        changed = true
                        if let view = map.view(for: existing) as? JourneyStickerAnnotationView {
                            view.onDirectTap = { [weak self] id in self?.handleDirectTap(stopID: id) }
                            view.configure(with: existing)
                        }
                    }
                } else {
                    let annotation = JourneyStopAnnotation(stopID: stop.id, coordinate: coord, labelText: label, isDark: parent.isDark)
                    annotation.featured = featured
                    annotation.artwork = artwork
                    stopAnnotations[stop.id] = annotation
                    toAdd.append(annotation)
                    changed = true
                }
            }
            if !toAdd.isEmpty { map.addAnnotations(toAdd) }
            return changed
        }

        private func handleDirectTap(stopID: String) {
            pendingMapSelectToIgnore = (stopID, ProcessInfo.processInfo.systemUptime)
            selectStop(id: stopID)
        }

        private func selectStop(id: String) {
            guard let stop = parent.stops.first(where: { $0.id == id }) else { return }
            parent.onSelectStop(stop)
        }

        private func apply(_ action: JourneyMapCommand.Action, to map: MKMapView) {
            #if os(iOS)
            let animateCamera = !UIAccessibility.isReduceMotionEnabled
            #else
            let animateCamera = !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
            #endif
            switch action {
            case .zoomIn:
                cameraCustomized = true
                let span = MKCoordinateSpan(
                    latitudeDelta: max(0.0012, map.region.span.latitudeDelta * 0.5),
                    longitudeDelta: max(0.0012, map.region.span.longitudeDelta * 0.5)
                )
                map.setRegion(MKCoordinateRegion(center: map.region.center, span: span), animated: animateCamera)
                publishMapState()
            case .zoomOut:
                cameraCustomized = true
                let span = MKCoordinateSpan(
                    latitudeDelta: min(90.0, map.region.span.latitudeDelta * 2.0),
                    longitudeDelta: min(120.0, map.region.span.longitudeDelta * 2.0)
                )
                map.setRegion(MKCoordinateRegion(center: map.region.center, span: span), animated: animateCamera)
                publishMapState()
            case .revealStop(let id):
                guard let coordinate = stopAnnotations[id]?.coordinate else { return }
                let point = map.convert(coordinate, toPointTo: map)
                let safeRect = visibleSafeRect(in: map)
                guard !safeRect.contains(point) else { return }
                cameraCustomized = true
                let shiftedPoint = CGPoint(
                    x: point.x + (map.bounds.midX - safeRect.midX),
                    y: point.y + (map.bounds.midY - safeRect.midY)
                )
                let targetCenter = map.convert(shiftedPoint, toCoordinateFrom: map)
                map.setCenter(targetCenter, animated: animateCamera)
                publishMapState()
            case .fitAll:
                fitAll(map, animated: animateCamera)
            }
        }

        private func visibleSafeRect(in map: MKMapView) -> CGRect {
            let insets = parent.cameraInsets
            let top = min(insets?.top ?? 110, map.bounds.height * 0.36)
            let bottom = min(insets?.bottom ?? 110, map.bounds.height * 0.42)
            let left = min(insets?.leading ?? 72, map.bounds.width * 0.25)
            let right = min(insets?.trailing ?? 72, map.bounds.width * 0.25)
            #if os(iOS)
            let minY = top
            #else
            let minY = map.isFlipped ? top : bottom
            #endif
            return CGRect(
                x: left,
                y: minY,
                width: max(40, map.bounds.width - left - right),
                height: max(40, map.bounds.height - top - bottom)
            )
        }

        private func fitAll(_ map: MKMapView, animated: Bool) {
            guard map.bounds.width > 0, map.bounds.height > 0 else { return }
            let coordinates = parent.stops.compactMap(\.coordinate) + parent.legs.flatMap(\.coordinates)
            var rect = MKMapRect.null
            for coordinate in coordinates {
                let point = MKMapPoint(coordinate)
                rect = rect.union(MKMapRect(x: point.x, y: point.y, width: 1, height: 1))
            }
            guard !rect.isNull else { return }
            let minimum = 650 * MKMapPointsPerMeterAtLatitude(MKMapPoint(x: rect.midX, y: rect.midY).coordinate.latitude)
            rect = rect.insetBy(dx: -max(0, (minimum - rect.width) / 2), dy: -max(0, (minimum - rect.height) / 2))
            let insets = parent.cameraInsets
            #if os(iOS)
            let padding = UIEdgeInsets(
                top: min(insets?.top ?? 92, map.bounds.height * 0.36),
                left: min(insets?.leading ?? 48, map.bounds.width * 0.25),
                bottom: min(insets?.bottom ?? 40, map.bounds.height * 0.42),
                right: min(insets?.trailing ?? 66, map.bounds.width * 0.25)
            )
            #else
            let padding = NSEdgeInsets(
                top: min(insets?.top ?? 92, map.bounds.height * 0.36),
                left: min(insets?.leading ?? 62, map.bounds.width * 0.25),
                bottom: min(insets?.bottom ?? 36, map.bounds.height * 0.42),
                right: min(insets?.trailing ?? 64, map.bounds.width * 0.25)
            )
            #endif
            cameraCustomized = false
            map.setVisibleMapRect(rect, edgePadding: padding, animated: animated)
            publishMapState()
        }

        func layout(_ map: MKMapView) {
            guard map.bounds.width > 0, map.bounds.height > 0 else { return }
            if size != map.bounds.size {
                size = map.bounds.size
                if !cameraCustomized {
                    fitAll(map, animated: false)
                    return
                }
                publishMapState()
                return
            }
            syncDecorations(on: map)
            if !cameraMoving {
                publishMapState()
            }
        }

        func mapView(_ mapView: MKMapView, rendererFor overlay: any MKOverlay) -> MKOverlayRenderer {
            if let routeOverlay = overlay as? JourneyRouteOverlay {
                let renderer = JourneyRouteRenderer(routeOverlay: routeOverlay)
                self.routeRenderer = renderer
                return renderer
            }
            return MKOverlayRenderer(overlay: overlay)
        }

        func mapView(_ mapView: MKMapView, viewFor annotation: any MKAnnotation) -> MKAnnotationView? {
            guard let stopAnnotation = annotation as? JourneyStopAnnotation else { return nil }
            let view = (mapView.dequeueReusableAnnotationView(
                withIdentifier: JourneyStickerAnnotationView.reuseID,
                for: stopAnnotation
            ) as? JourneyStickerAnnotationView) ?? JourneyStickerAnnotationView(
                annotation: stopAnnotation,
                reuseIdentifier: JourneyStickerAnnotationView.reuseID
            )
            view.onDirectTap = { [weak self] id in self?.handleDirectTap(stopID: id) }
            view.configure(with: stopAnnotation)
            return view
        }

        func mapView(_ mapView: MKMapView, didSelect view: MKAnnotationView) {
            if let annotation = view.annotation {
                mapView.deselectAnnotation(annotation, animated: false)
            }
            guard let stopAnnotation = view.annotation as? JourneyStopAnnotation else { return }
            if let pending = pendingMapSelectToIgnore,
               pending.stopID == stopAnnotation.stopID,
               ProcessInfo.processInfo.systemUptime - pending.time < 1.5 {
                pendingMapSelectToIgnore = nil
                return
            }
            selectStop(id: stopAnnotation.stopID)
        }

        func mapView(_ mapView: MKMapView, regionWillChangeAnimated animated: Bool) {
            cameraMoving = true
            let wasCustomized = cameraCustomized
            if (mapView as? JourneyMapView)?.hasActiveCameraGesture == true { cameraCustomized = true }
            #if os(iOS)
            (mapView as? JourneyMapView)?.startDisplayLinkIfNeeded()
            #endif
            syncDecorations(on: mapView)
            if cameraCustomized != wasCustomized {
                publishMapState()
            }
        }

        func mapView(_ mapView: MKMapView, regionDidChangeAnimated animated: Bool) {
            let stillGestureActive = (mapView as? JourneyMapView)?.hasActiveCameraGesture == true
            cameraMoving = stillGestureActive
            #if os(iOS)
            if !stillGestureActive { (mapView as? JourneyMapView)?.stopDisplayLink() }
            #endif
            if !stillGestureActive {
                let currentSpan = max(1e-7, mapView.region.span.latitudeDelta)
                let prevSpan = max(1e-7, lastRenderedLatitudeDelta)
                if abs(log2(currentSpan / prevSpan)) > 0.06 {
                    lastRenderedLatitudeDelta = currentSpan
                    routeRenderer?.setNeedsDisplay()
                }
            }
            syncDecorations(on: mapView)
            publishMapState()
        }

        func mapViewDidChangeVisibleRegion(_ mapView: MKMapView) {
            let wasCustomized = cameraCustomized
            if (mapView as? JourneyMapView)?.hasActiveCameraGesture == true { cameraCustomized = true }
            syncDecorations(on: mapView)
            if cameraCustomized != wasCustomized {
                publishMapState()
            }
        }

        func mapViewDidFinishLoadingMap(_ mapView: MKMapView) {
            tilesGraceTask?.cancel()
            tilesLoaded = true
            mapFailed = false
            (mapView as? JourneyMapView)?.lastRenderedGeometryKey = stopGeometrySignature
            syncDecorations(on: mapView)
            publishMapState()
        }

        func mapViewDidFinishRenderingMap(_ mapView: MKMapView, fullyRendered: Bool) {
            if fullyRendered {
                tilesGraceTask?.cancel()
                tilesLoaded = true
                mapFailed = false
                (mapView as? JourneyMapView)?.lastRenderedGeometryKey = stopGeometrySignature
            }
            syncDecorations(on: mapView)
            publishMapState()
        }

        func mapViewDidFailLoadingMap(_ mapView: MKMapView, withError error: any Error) {
            mapFailed = true
            routesResolved = true
            syncDecorations(on: mapView)
            publishMapState()
        }

        func syncDecorations(on map: MKMapView) {
            guard let journeyMap = map as? JourneyMapView,
                  map.bounds.width.isFinite, map.bounds.height.isFinite,
                  map.bounds.width > 1, map.bounds.height > 1,
                  map.window != nil else { return }
            let legBadges: [JourneyScreenDecorationView.LegBadgeSamples] = renderedLegs.compactMap { leg in
                guard let caption = leg.timeCaption, !leg.badgeSamples.isEmpty else { return nil }
                let samples: [(point: CGPoint, angle: CGFloat)] = leg.badgeSamples.compactMap { sample in
                    let screenPt = map.convert(sample.point.coordinate, toPointTo: journeyMap.decorationView)
                    guard screenPt.x.isFinite, screenPt.y.isFinite, sample.angle.isFinite else { return nil }
                    return (point: screenPt, angle: CGFloat(sample.angle))
                }
                guard !samples.isEmpty else { return nil }
                return JourneyScreenDecorationView.LegBadgeSamples(caption: caption, samples: samples)
            }
            let pinFrames: [CGRect] = legBadges.isEmpty ? [] : stopAnnotations.values.compactMap { stop in
                guard let view = map.view(for: stop) else { return nil }
                let rect = view.convert(view.bounds, to: journeyMap.decorationView)
                guard rect.minX.isFinite, rect.minY.isFinite, rect.width.isFinite, rect.height.isFinite else { return nil }
                return rect
            }
            journeyMap.decorationView.update(
                pinFrames: pinFrames,
                legBadges: legBadges,
                isDark: parent.isDark
            )
        }

        private func publishMapState() {
            var projection = JourneyProjection()
            projection.mapLoaded = tilesLoaded && routesResolved
            projection.mapFailed = mapFailed
            projection.cameraCustomized = cameraCustomized

            guard projection != lastPublishedProjection else { return }
            lastPublishedProjection = projection

            projectionTask?.cancel()
            if !isUpdating {
                parent.project(projection)
            } else {
                projectionTask = Task { [weak self] in
                    await Task.yield()
                    guard !Task.isCancelled else { return }
                    self?.parent.project(projection)
                }
            }
        }
    }
}

// MARK: - World-Locked Native Route Overlay & Renderer

private struct RenderedRouteLeg: Sendable {
    let id: String
    let timeCaption: String?
    let points: [MKMapPoint]
    let chevronSample: (point: MKMapPoint, angle: Double)?
    let badgeSamples: [(point: MKMapPoint, angle: Double)]
}

private final class JourneyRouteOverlay: NSObject, MKOverlay, @unchecked Sendable {
    let coordinate: CLLocationCoordinate2D
    let boundingMapRect: MKMapRect = .world
    let legs: [RenderedRouteLeg]
    let isDark: Bool

    init(legs: [RenderedRouteLeg], isDark: Bool) {
        self.legs = legs
        self.isDark = isDark
        self.coordinate = legs.first?.points.first?.coordinate ?? CLLocationCoordinate2D(latitude: 0, longitude: 0)
        super.init()
    }
}

private final class JourneyRouteRenderer: MKOverlayRenderer {
    private let legs: [RenderedRouteLeg]
    private let isDark: Bool

    init(routeOverlay: JourneyRouteOverlay) {
        self.legs = routeOverlay.legs
        self.isDark = routeOverlay.isDark
        super.init(overlay: routeOverlay)
    }

    override func draw(_ mapRect: MKMapRect, zoomScale: MKZoomScale, in context: CGContext) {
        guard zoomScale > 0, !legs.isEmpty else { return }
        let invScale = 1.0 / CGFloat(zoomScale)
        let casingColor = JourneySurfaceColors.routeCasing(isDark: isDark)
        let ribbonColor = JourneySurfaceColors.routeRibbon(isDark: isDark)
        let chevronColor = JourneySurfaceColors.pinRim(isDark: isDark)

        context.saveGState()
        context.setLineCap(.round)
        context.setLineJoin(.round)

        for leg in legs where leg.points.count >= 2 {
            let path = CGMutablePath()
            path.move(to: point(for: leg.points[0]))
            for idx in 1..<leg.points.count {
                path.addLine(to: point(for: leg.points[idx]))
            }

            context.addPath(path)
            context.setStrokeColor(casingColor)
            context.setLineWidth(8.2 * invScale)
            context.strokePath()

            context.addPath(path)
            context.setStrokeColor(ribbonColor)
            context.setLineWidth(3.6 * invScale)
            context.strokePath()

            if let sample = leg.chevronSample {
                let mid = point(for: sample.point)
                let angle = CGFloat(sample.angle)
                let arm = 5.0 * invScale
                let tip = 1.5 * invScale
                let chevron = CGMutablePath()
                chevron.move(to: CGPoint(x: mid.x - arm * cos(angle - 0.62), y: mid.y - arm * sin(angle - 0.62)))
                chevron.addLine(to: CGPoint(x: mid.x + tip * cos(angle), y: mid.y + tip * sin(angle)))
                chevron.addLine(to: CGPoint(x: mid.x - arm * cos(angle + 0.62), y: mid.y - arm * sin(angle + 0.62)))
                context.addPath(chevron)
                context.setStrokeColor(chevronColor)
                context.setLineWidth(1.5 * invScale)
                context.strokePath()
            }
        }
        context.restoreGState()
    }
}

// MARK: - Native Ceramic Pebble Stop Annotations

private final class JourneyStopAnnotation: NSObject, MKAnnotation {
    let stopID: String
    dynamic var coordinate: CLLocationCoordinate2D
    var labelText: String
    var featured = false
    var artwork: URL?
    var isDark: Bool

    init(stopID: String, coordinate: CLLocationCoordinate2D, labelText: String, isDark: Bool) {
        self.stopID = stopID
        self.coordinate = coordinate
        self.labelText = labelText
        self.isDark = isDark
        super.init()
    }
}

/// Thread-safe pure CoreGraphics marker rasterizer + cache for map sticker pins.
/// Replaces per-tap SwiftUI `ImageRenderer` instantiation so selecting a sticker is an O(1) cache hit.
final class JourneyMarkerImageCache: @unchecked Sendable {
    static let shared = JourneyMarkerImageCache()
    static let anchorSize: CGFloat = 12

    private let cache: NSCache<NSString, PlatformIllustrationImage> = {
        let store = NSCache<NSString, PlatformIllustrationImage>()
        store.countLimit = 256
        store.totalCostLimit = 32 * 1024 * 1024
        return store
    }()

    static func cacheKey(artworkURL: URL?, featured: Bool, isDark: Bool, scale: CGFloat) -> NSString {
        let bucketScale = max(2, Int(scale.rounded()))
        let urlPart = artworkURL?.absoluteString ?? "placeholder"
        return "\(urlPart)|\(featured ? 1 : 0)|\(isDark ? 1 : 0)|\(bucketScale)" as NSString
    }

    func cached(artworkURL: URL?, featured: Bool, isDark: Bool, scale: CGFloat) -> PlatformIllustrationImage? {
        cache.object(forKey: Self.cacheKey(artworkURL: artworkURL, featured: featured, isDark: isDark, scale: scale))
    }

    /// Pre-renders both unselected and featured marker variants off the main thread.
    func prewarm(url: URL, isDark: Bool, scale: CGFloat) async {
        let s = max(2, scale.rounded())
        let hasNormal = cached(artworkURL: url, featured: false, isDark: isDark, scale: s) != nil
        let hasFeatured = cached(artworkURL: url, featured: true, isDark: isDark, scale: s) != nil
        if hasNormal && hasFeatured { return }
        guard let artwork = await LifeIllustrationImageCache.shared.loadArtwork(url) else { return }
        if Task.isCancelled { return }
        await Task.detached(priority: .userInitiated) { [self] in
            if !hasNormal {
                _ = self.image(artwork: artwork, artworkURL: url, featured: false, isDark: isDark, scale: s)
            }
            if !hasFeatured {
                _ = self.image(artwork: artwork, artworkURL: url, featured: true, isDark: isDark, scale: s)
            }
        }.value
    }

    func image(
        artwork: PlatformIllustrationImage?,
        artworkURL: URL?,
        featured: Bool,
        isDark: Bool,
        scale: CGFloat
    ) -> PlatformIllustrationImage {
        let effectiveURL = artwork == nil ? nil : artworkURL
        let s = max(2, scale.rounded())
        let key = Self.cacheKey(artworkURL: effectiveURL, featured: featured, isDark: isDark, scale: s)
        if let hit = cache.object(forKey: key) {
            return hit
        }
        let rendered = Self.renderMarker(artwork: artwork, featured: featured, isDark: isDark, scale: s)
        let cost = Int(rendered.size.width * rendered.size.height * s * s * 4)
        cache.setObject(rendered, forKey: key, cost: max(1, cost))
        return rendered
    }

    private static func renderMarker(
        artwork: PlatformIllustrationImage?,
        featured: Bool,
        isDark: Bool,
        scale: CGFloat
    ) -> PlatformIllustrationImage {
        let gap: CGFloat = 2
        let padX: CGFloat = 3
        let padTop: CGFloat = 2
        let boxSize: CGSize = artwork != nil
            ? (featured ? CGSize(width: 80, height: 60) : CGSize(width: 62, height: 46))
            : CGSize(width: 44, height: 30)
        let canvasSize = CGSize(
            width: boxSize.width + padX * 2,
            height: padTop + boxSize.height + gap + anchorSize
        )
        let pixelW = max(1, Int((canvasSize.width * scale).rounded()))
        let pixelH = max(1, Int((canvasSize.height * scale).rounded()))

        let colorSpace = CGColorSpaceCreateDeviceRGB()
        let bitmapInfo = CGImageAlphaInfo.premultipliedLast.rawValue | CGBitmapInfo.byteOrder32Big.rawValue
        guard let ctx = CGContext(
            data: nil,
            width: pixelW,
            height: pixelH,
            bitsPerComponent: 8,
            bytesPerRow: pixelW * 4,
            space: colorSpace,
            bitmapInfo: bitmapInfo
        ) else {
            return artwork ?? PlatformIllustrationImage()
        }

        ctx.scaleBy(x: scale, y: scale)
        ctx.interpolationQuality = .high

        let ink = isDark ? CGColor(gray: 1, alpha: 1) : CGColor(gray: 0, alpha: 1)
        let rim = isDark ? CGColor(gray: 0, alpha: 1) : CGColor(gray: 1, alpha: 1)

        // Bottom-up CGContext: anchor dot sits at y = [0, anchorSize], artwork sits at y >= anchorSize + gap.
        let artBottomY = anchorSize + gap
        if let artwork, let cgImage = cgImage(from: artwork), cgImage.width > 0, cgImage.height > 0 {
            let aspect = CGFloat(cgImage.width) / CGFloat(cgImage.height)
            let fitW: CGFloat
            let fitH: CGFloat
            if boxSize.width / boxSize.height > aspect {
                fitH = boxSize.height
                fitW = fitH * aspect
            } else {
                fitW = boxSize.width
                fitH = fitW / aspect
            }
            let drawRect = CGRect(
                x: (canvasSize.width - fitW) * 0.5,
                y: artBottomY,
                width: fitW,
                height: fitH
            )
            ctx.saveGState()
            ctx.setShadow(
                offset: CGSize(width: 0, height: -1 * scale),
                blur: 1.5 * scale,
                color: CGColor(gray: 0, alpha: 0.14)
            )
            ctx.draw(cgImage, in: drawRect)
            ctx.restoreGState()
        } else {
            let cardW: CGFloat = 32
            let cardH: CGFloat = 26
            let cardRect = CGRect(
                x: (canvasSize.width - cardW) * 0.5,
                y: artBottomY,
                width: cardW,
                height: cardH
            )
            let cardPath = CGPath(roundedRect: cardRect, cornerWidth: 6, cornerHeight: 6, transform: nil)
            ctx.saveGState()
            ctx.addPath(cardPath)
            ctx.setFillColor(rim)
            ctx.fillPath()

            // Minimal crisp photo glyph inside placeholder badge
            let frameRect = cardRect.insetBy(dx: 8, dy: 7)
            ctx.setStrokeColor(ink)
            ctx.setLineWidth(1.3)
            ctx.stroke(frameRect)
            ctx.setFillColor(ink)
            ctx.fillEllipse(in: CGRect(x: frameRect.minX + 3, y: frameRect.maxY - 5, width: 2.5, height: 2.5))
            ctx.move(to: CGPoint(x: frameRect.minX + 2, y: frameRect.minY + 1.5))
            ctx.addLine(to: CGPoint(x: frameRect.midX - 1, y: frameRect.midY + 1))
            ctx.addLine(to: CGPoint(x: frameRect.maxX - 2, y: frameRect.minY + 1.5))
            ctx.closePath()
            ctx.fillPath()
            ctx.restoreGState()
        }

        // Anchor dot centered at (canvasSize.width / 2, anchorSize / 2)
        let cx = canvasSize.width * 0.5
        let cy = anchorSize * 0.5
        ctx.saveGState()
        if featured {
            let outer = CGRect(x: cx - anchorSize * 0.5, y: cy - anchorSize * 0.5, width: anchorSize, height: anchorSize)
            ctx.setFillColor(rim)
            ctx.fillEllipse(in: outer)
            ctx.setStrokeColor(ink)
            ctx.setLineWidth(1.5)
            ctx.strokeEllipse(in: outer.insetBy(dx: 0.75, dy: 0.75))
        }
        let dotDiameter: CGFloat = 7
        let dotRect = CGRect(x: cx - dotDiameter * 0.5, y: cy - dotDiameter * 0.5, width: dotDiameter, height: dotDiameter)
        ctx.setFillColor(ink)
        ctx.fillEllipse(in: dotRect)
        ctx.setStrokeColor(rim)
        ctx.setLineWidth(1)
        ctx.strokeEllipse(in: dotRect.insetBy(dx: 0.5, dy: 0.5))
        ctx.restoreGState()

        guard let outCG = ctx.makeImage() else {
            return artwork ?? PlatformIllustrationImage()
        }
        #if os(iOS)
        return UIImage(cgImage: outCG, scale: scale, orientation: .up)
        #else
        return NSImage(cgImage: outCG, size: canvasSize)
        #endif
    }

    private static func cgImage(from image: PlatformIllustrationImage) -> CGImage? {
        #if os(iOS)
        return image.cgImage
        #else
        return image.cgImage(forProposedRect: nil, context: nil, hints: nil)
        #endif
    }
}

private final class JourneyStickerAnnotationView: MKAnnotationView {
    static let reuseID = "JourneyStickerAnnotationView"
    var onDirectTap: ((String) -> Void)?
    private var artworkURL: URL?
    private var artwork: PlatformIllustrationImage?
    private var artworkTask: Task<Void, Never>?
    private var lastRenderKey: NSString?

    override func prepareForReuse() {
        super.prepareForReuse()
        artworkTask?.cancel()
        artworkTask = nil
        artworkURL = nil
        artwork = nil
        lastRenderKey = nil
        onDirectTap = nil
        image = nil
        centerOffset = .zero
    }

    override init(annotation: (any MKAnnotation)?, reuseIdentifier: String?) {
        super.init(annotation: annotation, reuseIdentifier: reuseIdentifier)
        canShowCallout = false
        displayPriority = .required
        zPriority = .max
        collisionMode = .none
        centerOffset = .zero
        #if os(iOS)
        let tap = UITapGestureRecognizer(target: self, action: #selector(handleDirectTap))
        tap.numberOfTapsRequired = 1
        tap.cancelsTouchesInView = true
        tap.delaysTouchesBegan = false
        addGestureRecognizer(tap)
        #else
        let click = NSClickGestureRecognizer(target: self, action: #selector(handleDirectTap))
        click.numberOfClicksRequired = 1
        addGestureRecognizer(click)
        #endif
    }

    @available(*, unavailable)
    required init?(coder aDecoder: NSCoder) { fatalError("unavailable") }

    @objc private func handleDirectTap() {
        guard let stop = annotation as? JourneyStopAnnotation else { return }
        onDirectTap?(stop.stopID)
    }

    private var renderScale: CGFloat {
        #if os(iOS)
        return max(2, traitCollection.displayScale)
        #else
        return max(2, window?.backingScaleFactor ?? 2)
        #endif
    }

    func configure(with stop: JourneyStopAnnotation) {
        self.annotation = stop
        #if os(iOS)
        self.accessibilityIdentifier = "lifeIllustration.map.pin.\(stop.stopID)"
        self.accessibilityLabel = stop.labelText
        if stop.featured { accessibilityTraits.insert(.selected) } else { accessibilityTraits.remove(.selected) }
        #else
        self.setAccessibilityIdentifier("lifeIllustration.map.pin.\(stop.stopID)")
        self.setAccessibilityLabel(stop.labelText)
        self.setAccessibilitySelected(stop.featured)
        #endif
        zPriority = stop.featured ? .max : .defaultUnselected

        let scale = renderScale
        if let url = stop.artwork,
           let cachedMarker = JourneyMarkerImageCache.shared.cached(
               artworkURL: url,
               featured: stop.featured,
               isDark: stop.isDark,
               scale: scale
           ) {
            artworkTask?.cancel()
            artworkTask = nil
            artworkURL = url
            artwork = LifeIllustrationImageCache.shared.cachedArtwork(url) ?? artwork
            let key = JourneyMarkerImageCache.cacheKey(artworkURL: url, featured: stop.featured, isDark: stop.isDark, scale: scale)
            applyMarkerImage(cachedMarker, key: key)
            return
        }

        if artworkURL != stop.artwork {
            artworkTask?.cancel()
            artworkTask = nil
            artworkURL = stop.artwork
            if let url = stop.artwork, let cachedArt = LifeIllustrationImageCache.shared.cachedArtwork(url) {
                artwork = cachedArt
            } else {
                artwork = nil
                if let url = stop.artwork {
                    let isDark = stop.isDark
                    artworkTask = Task { [weak self] in
                        await JourneyMarkerImageCache.shared.prewarm(url: url, isDark: isDark, scale: scale)
                        guard !Task.isCancelled, let self, self.artworkURL == url,
                              let current = self.annotation as? JourneyStopAnnotation else { return }
                        self.artwork = LifeIllustrationImageCache.shared.cachedArtwork(url)
                        self.drawMarker(for: current)
                    }
                }
            }
        }
        drawMarker(for: stop)
    }

    private func drawMarker(for stop: JourneyStopAnnotation) {
        let scale = renderScale
        let effectiveURL = artwork == nil ? nil : artworkURL
        let key = JourneyMarkerImageCache.cacheKey(artworkURL: effectiveURL, featured: stop.featured, isDark: stop.isDark, scale: scale)
        if lastRenderKey == key, image != nil { return }
        let rendered = JourneyMarkerImageCache.shared.image(
            artwork: artwork,
            artworkURL: effectiveURL,
            featured: stop.featured,
            isDark: stop.isDark,
            scale: scale
        )
        applyMarkerImage(rendered, key: key)
    }

    private func applyMarkerImage(_ markerImage: PlatformIllustrationImage, key: NSString) {
        guard lastRenderKey != key || image == nil else { return }
        lastRenderKey = key
        image = markerImage
        centerOffset = CGPoint(x: 0, y: -(markerImage.size.height - JourneyMarkerImageCache.anchorSize) / 2)
    }
}

// MARK: - Transit badges

fileprivate final class JourneyScreenDecorationView: JourneyNativeView {
    struct LegBadgeSamples {
        let caption: String
        let samples: [(point: CGPoint, angle: CGFloat)]
    }

    private var pinFrames: [CGRect] = []
    private var legBadges: [LegBadgeSamples] = []
    private var isDark = false
    private var lastRenderDigest: Int?

    #if os(iOS)
    override func hitTest(_ point: CGPoint, with event: UIEvent?) -> UIView? { nil }
    #else
    override var isFlipped: Bool { true }
    override func hitTest(_ point: NSPoint) -> NSView? { nil }
    #endif

        private static func quantize(_ value: CGFloat) -> Int {
            guard value.isFinite else { return Int.min }
            let scaled = (value * 2).rounded()
            let clamped = max(-1_000_000, min(1_000_000, scaled))
            return Int(clamped)
        }

        func update(
            pinFrames: [CGRect],
            legBadges: [LegBadgeSamples],
            isDark: Bool
        ) {
            if legBadges.isEmpty || !bounds.width.isFinite || !bounds.height.isFinite {
                if !isHidden {
                    self.pinFrames = []
                    self.legBadges = []
                    self.lastRenderDigest = nil
                    isHidden = true
                }
                return
            }
            var hasher = Hasher()
            hasher.combine(isDark)
            hasher.combine(Self.quantize(bounds.width))
            hasher.combine(Self.quantize(bounds.height))
            hasher.combine(pinFrames.count)
            for rect in pinFrames {
                hasher.combine(Self.quantize(rect.minX))
                hasher.combine(Self.quantize(rect.minY))
                hasher.combine(Self.quantize(rect.width))
                hasher.combine(Self.quantize(rect.height))
            }
            hasher.combine(legBadges.count)
            for badge in legBadges {
                hasher.combine(badge.caption)
                hasher.combine(badge.samples.count)
                for sample in badge.samples {
                    hasher.combine(Self.quantize(sample.point.x))
                    hasher.combine(Self.quantize(sample.point.y))
                }
            }
        let digest = hasher.finalize()
        if !isHidden && digest == lastRenderDigest {
            return
        }
        self.pinFrames = pinFrames
        self.legBadges = legBadges
        self.isDark = isDark
        self.lastRenderDigest = digest
        isHidden = false
        #if os(iOS)
        setNeedsDisplay()
        #else
        needsDisplay = true
        #endif
    }

    override func draw(_ rect: CGRect) {
        #if os(iOS)
        guard let context = UIGraphicsGetCurrentContext() else { return }
        #else
        guard let context = NSGraphicsContext.current?.cgContext else { return }
        #endif
        let size = bounds.size
        guard size.width > 0, size.height > 0 else { return }

        let casingColor = JourneySurfaceColors.routeCasing(isDark: isDark)
        let stemColor = JourneySurfaceColors.connectorStem(isDark: isDark)
        let cardFill = JourneySurfaceColors.cardFill(isDark: isDark)
        let cardBorder = JourneySurfaceColors.cardBorder(isDark: isDark)
        let badgeFont = JourneyNativeFont.monospacedSystemFont(ofSize: 9.5, weight: .medium)
        let badgeTextColor = JourneySurfaceColors.nativeCardInk(isDark: isDark)

        // 1. Compact transit time pills hugging the world-anchored route
        var placedBadges: [CGRect] = []
        for leg in legBadges {
            var chosen: (badgeCenter: CGPoint, routeAnchor: CGPoint)?
            outer: for sample in leg.samples {
                let anchor = sample.point
                let nx = -sin(sample.angle), ny = cos(sample.angle)
                for offset: CGFloat in [0, 26, -26, 48, -48, 72, -72, 96, -96] {
                    let candidate = CGPoint(
                        x: min(size.width - 52, max(52, anchor.x + nx * offset)),
                        y: min(size.height - 24, max(16, anchor.y + ny * offset))
                    )
                    let hitRect = CGRect(x: candidate.x - 48, y: candidate.y - 12, width: 96, height: 24)
                    let clearOfBadges = !placedBadges.contains { $0.insetBy(dx: -6, dy: -4).intersects(hitRect) }
                    let clearOfPins = !pinFrames.contains { hitRect.intersects($0) }
                    if clearOfBadges && clearOfPins {
                        chosen = (candidate, anchor)
                        break outer
                    }
                }
            }
            guard let chosen else { continue }
            let pill = CGRect(x: chosen.badgeCenter.x - 46, y: chosen.badgeCenter.y - 10, width: 92, height: 20)
            placedBadges.append(pill)
            let dist = hypot(chosen.badgeCenter.x - chosen.routeAnchor.x, chosen.badgeCenter.y - chosen.routeAnchor.y)
            if dist > 10 {
                let mid = CGPoint(
                    x: (chosen.routeAnchor.x + chosen.badgeCenter.x) * 0.5 - (chosen.badgeCenter.y - chosen.routeAnchor.y) * 0.22,
                    y: (chosen.routeAnchor.y + chosen.badgeCenter.y) * 0.5 + (chosen.badgeCenter.x - chosen.routeAnchor.x) * 0.22
                )
                let stem = CGMutablePath()
                stem.move(to: chosen.routeAnchor)
                stem.addQuadCurve(to: chosen.badgeCenter, control: mid)
                context.saveGState()
                context.setLineCap(.round)
                context.addPath(stem)
                context.setStrokeColor(casingColor)
                context.setLineWidth(2.8)
                context.strokePath()
                context.addPath(stem)
                context.setStrokeColor(stemColor)
                context.setLineWidth(1.2)
                context.strokePath()
                context.restoreGState()
            }
            let pillPath = CGPath(roundedRect: pill, cornerWidth: 10, cornerHeight: 10, transform: nil)
            context.saveGState()
            context.addPath(pillPath)
            context.setFillColor(cardFill)
            context.fillPath()
            context.addPath(pillPath)
            context.setStrokeColor(cardBorder)
            context.setLineWidth(0.8)
            context.strokePath()
            let caption = leg.caption as NSString
            let attrs: [NSAttributedString.Key: Any] = [.font: badgeFont, .foregroundColor: badgeTextColor]
            let textSize = caption.size(withAttributes: attrs)
            caption.draw(
                at: CGPoint(x: chosen.badgeCenter.x - textSize.width * 0.5, y: chosen.badgeCenter.y - textSize.height * 0.5),
                withAttributes: attrs
            )
            context.restoreGState()
        }

    }
}

private enum JourneySurfaceColors {
    static func routeCasing(isDark: Bool, alphaMultiplier: CGFloat = 1.0) -> CGColor {
        isDark
            ? CGColor(srgbRed: 0.095, green: 0.090, blue: 0.084, alpha: 0.92 * alphaMultiplier)
            : CGColor(srgbRed: 0.992, green: 0.988, blue: 0.976, alpha: 0.94 * alphaMultiplier)
    }

    static func routeRibbon(isDark: Bool) -> CGColor {
        isDark
            ? CGColor(srgbRed: 0.925, green: 0.902, blue: 0.855, alpha: 1.0)
            : CGColor(srgbRed: 0.175, green: 0.162, blue: 0.146, alpha: 1.0)
    }

    static func connectorStem(isDark: Bool) -> CGColor {
        isDark
            ? CGColor(srgbRed: 0.88, green: 0.85, blue: 0.80, alpha: 0.62)
            : CGColor(srgbRed: 0.22, green: 0.20, blue: 0.18, alpha: 0.60)
    }

    static func pinRim(isDark: Bool) -> CGColor {
        isDark
            ? CGColor(srgbRed: 0.13, green: 0.12, blue: 0.11, alpha: 1.0)
            : CGColor(srgbRed: 0.992, green: 0.988, blue: 0.976, alpha: 1.0)
    }

    static func cardFill(isDark: Bool) -> CGColor {
        isDark
            ? CGColor(srgbRed: 0.148, green: 0.143, blue: 0.136, alpha: 0.95)
            : CGColor(srgbRed: 0.992, green: 0.988, blue: 0.976, alpha: 0.96)
    }

    static func cardBorder(isDark: Bool) -> CGColor {
        isDark
            ? CGColor(srgbRed: 0.94, green: 0.92, blue: 0.88, alpha: 0.14)
            : CGColor(srgbRed: 0.14, green: 0.13, blue: 0.11, alpha: 0.13)
    }

    static func nativeCardInk(isDark: Bool) -> JourneyNativeColor {
        isDark
            ? JourneyNativeColor(red: 0.965, green: 0.953, blue: 0.930, alpha: 1.0)
            : JourneyNativeColor(red: 0.105, green: 0.100, blue: 0.094, alpha: 1.0)
    }
}
