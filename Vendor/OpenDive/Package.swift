// swift-tools-version: 6.0
import PackageDescription

// MoMo Agent links the upstream executor, input dependencies and screen utilities.
let package = Package(
    name: "OpenDive",
    platforms: [.macOS(.v14)],
    products: [.library(name: "DiveKit", targets: ["DiveKit"])],
    targets: [
        .target(name: "DiveKit", swiftSettings: [.swiftLanguageMode(.v5)]),
        .testTarget(name: "DiveKitTests", dependencies: ["DiveKit"], swiftSettings: [.swiftLanguageMode(.v5)]),
    ]
)
