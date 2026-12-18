// swift-tools-version: 6.0
import PackageDescription

// MoMo Agent links the upstream executor, input dependencies and screen utilities.
let package = Package(
    name: "OpenDive",
    platforms: [.macOS(.v14)],
    products: [.library(name: "DiveKit", targets: ["DiveKit", "FreefallCore"])],
    targets: [
        .target(name: "FreefallCore", swiftSettings: [.swiftLanguageMode(.v5)]),
        .target(name: "DiveKit", dependencies: ["FreefallCore"], swiftSettings: [.swiftLanguageMode(.v5)]),
        .testTarget(name: "FreefallCoreTests", dependencies: ["FreefallCore"]),
        .testTarget(name: "DiveKitTests", dependencies: ["DiveKit"], swiftSettings: [.swiftLanguageMode(.v5)]),
    ]
)
