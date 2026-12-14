import CryptoKit
import Foundation
import XCTest
@testable import MoMoMacSpeech

private final class MockModelURLProtocol: URLProtocol {
    struct Asset {
        let data: Data
        let ignoreRange: Bool
        let overrideStatusCode: Int?
    }

    private static let lock = NSLock()
    private nonisolated(unsafe) static var assets: [String: Asset] = [:]
    private nonisolated(unsafe) static var hostAssets: [String: [String: Asset]] = [:]
    private nonisolated(unsafe) static var requestLog: [(host: String, path: String, range: String?)] = []

    static func reset(assets: [String: Asset], hostAssets: [String: [String: Asset]] = [:]) {
        lock.lock()
        self.assets = assets
        self.hostAssets = hostAssets
        self.requestLog = []
        lock.unlock()
    }

    static func recordedRequests() -> [(host: String, path: String, range: String?)] {
        lock.lock()
        defer { lock.unlock() }
        return requestLog
    }

    override class func canInit(with request: URLRequest) -> Bool {
        guard let host = request.url?.host else { return false }
        return host == "mac-speech-models.test" || host.hasSuffix(".mac-speech-models.test")
    }

    override class func canonicalRequest(for request: URLRequest) -> URLRequest {
        request
    }

    override func startLoading() {
        guard let url = request.url else {
            client?.urlProtocol(self, didFailWithError: URLError(.badURL))
            return
        }
        let host = url.host ?? ""
        let name = url.path.hasPrefix("/release/") ? String(url.path.dropFirst("/release/".count)) : url.lastPathComponent
        let rangeHeader = request.value(forHTTPHeaderField: "Range")

        Self.lock.lock()
        Self.requestLog.append((host, name, rangeHeader))
        let asset = Self.hostAssets[host]?[name] ?? Self.assets[name]
        Self.lock.unlock()

        guard let asset else {
            let resp = HTTPURLResponse(url: url, statusCode: 404, httpVersion: "HTTP/1.1", headerFields: nil)!
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocolDidFinishLoading(self)
            return
        }

        if let code = asset.overrideStatusCode {
            let resp = HTTPURLResponse(url: url, statusCode: code, httpVersion: "HTTP/1.1", headerFields: nil)!
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocolDidFinishLoading(self)
            return
        }

        if !asset.ignoreRange,
           let rangeHeader,
           rangeHeader.hasPrefix("bytes="),
           let dash = rangeHeader.firstIndex(of: "-") {
            let startStr = String(rangeHeader[rangeHeader.index(rangeHeader.startIndex, offsetBy: 6)..<dash])
            let endStr = String(rangeHeader[rangeHeader.index(after: dash)...])
            if let start = Int(startStr), let end = Int(endStr), start >= 0, end >= start, end < asset.data.count {
                let slice = asset.data[start...end]
                let headers = [
                    "Content-Range": "bytes \(start)-\(end)/\(asset.data.count)",
                    "Content-Length": "\(slice.count)",
                ]
                let resp = HTTPURLResponse(url: url, statusCode: 206, httpVersion: "HTTP/1.1", headerFields: headers)!
                client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
                client?.urlProtocol(self, didLoad: Data(slice))
                client?.urlProtocolDidFinishLoading(self)
                return
            }
        }

        let headers = ["Content-Length": "\(asset.data.count)"]
        let resp = HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: headers)!
        client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: asset.data)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

final class MacSpeechModelInstallerTests: XCTestCase {
    private static func makeSession() -> URLSession {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [MockModelURLProtocol.self]
        return URLSession(configuration: cfg)
    }

    private static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    func testBundledCatalogIsValidAndPinnedToRelease() throws {
        let catalog = try MacSpeechModelCatalog.bundled()
        XCTAssertEqual(catalog.identifier, MacSpeechModelCatalog.defaultIdentifier)
        XCTAssertTrue(
            catalog.baseURL.absoluteString.hasPrefix("https://huggingface.co/xilanhua12138/MoMo-Agent-Mac-Speech-CoreML/resolve/"),
            "Unexpected baseURL: \(catalog.baseURL)"
        )
        XCTAssertTrue(
            catalog.fallbackBaseURLs.first?.absoluteString.hasPrefix("https://www.modelscope.cn/models/asdjlkasjdasd/MoMo-Agent-Mac-Speech-CoreML/resolve/") == true,
            "Expected ModelScope as primary China mirror in bundled catalog: \(catalog.fallbackBaseURLs)"
        )
        XCTAssertTrue(
            catalog.fallbackBaseURLs.contains {
                $0.absoluteString.hasPrefix("https://hf-mirror.com/xilanhua12138/MoMo-Agent-Mac-Speech-CoreML/resolve/")
            },
            "Expected hf-mirror.com fallback in bundled catalog: \(catalog.fallbackBaseURLs)"
        )
        XCTAssertEqual(catalog.orderedBaseURLs(for: .official, regionCode: "CN").first?.host, "huggingface.co")
        XCTAssertEqual(catalog.orderedBaseURLs(for: .chinaMirror, regionCode: "US").first?.host, "www.modelscope.cn")
        XCTAssertEqual(catalog.orderedBaseURLs(for: .automatic, regionCode: "CN").first?.host, "www.modelscope.cn")
        XCTAssertEqual(catalog.orderedBaseURLs(for: .automatic, regionCode: "US").first?.host, "huggingface.co")
        XCTAssertEqual(catalog.files.count, 39)
        XCTAssertTrue(catalog.files.first?.path.hasPrefix("SileroVAD/") == true)
        XCTAssertTrue(catalog.files.contains { $0.path == "ReDimNet2Plus/ReDimNet2Plus.mlmodelc/weights/weight.bin" })
        XCTAssertTrue(catalog.files.contains { $0.path == "MOSSCoreML/MOSSAudioEncoder.mlmodelc/weights/weight.bin" })
        XCTAssertTrue(catalog.files.contains { $0.path == "MOSSCoreML/MOSSDecoder.mlmodelc/weights/weight.bin" })
        XCTAssertTrue(catalog.files.contains { $0.path == "MOSSCoreML/embedding.int8.bin" })
        XCTAssertTrue(catalog.files.contains { $0.path == "AudioSetAST/ast_config.json" })
        XCTAssertTrue(catalog.files.contains { $0.path == "AudioSetAST/audioset_labels.json" })
        XCTAssertEqual(catalog.files.last?.path, "AudioSetAST/AudioSetAST.mlmodelc/weights/weight.bin")
        XCTAssertGreaterThan(catalog.totalBytes, 1_500_000_000)
    }

    func testCatalogValidationRejectsUnsafeURLsAndPaths() {
        let goodHash = String(repeating: "a", count: 64)
        let validFile = MacSpeechModelCatalog.File(path: "SileroVAD/config.json", asset: "SileroVAD__config.json", byteCount: 12, sha256: goodHash)

        // Non-HTTPS URL rejected
        let httpCatalog = MacSpeechModelCatalog(
            identifier: "test",
            baseURL: URL(string: "http://example.com/models/")!,
            files: [validFile]
        )
        XCTAssertThrowsError(try httpCatalog.validate())

        // Path traversal rejected
        let traversalCatalog = MacSpeechModelCatalog(
            identifier: "test",
            baseURL: URL(string: "https://example.com/models/")!,
            files: [MacSpeechModelCatalog.File(path: "../evil.bin", asset: "evil.bin", byteCount: 12, sha256: goodHash)]
        )
        XCTAssertThrowsError(try traversalCatalog.validate())

        // Invalid fallback URL rejected
        let httpFallbackCatalog = MacSpeechModelCatalog(
            identifier: "test",
            baseURL: URL(string: "https://example.com/models/")!,
            fallbackBaseURLs: [URL(string: "http://mirror.example.com/models/")!],
            files: [validFile]
        )
        XCTAssertThrowsError(try httpFallbackCatalog.validate())

        // Invalid SHA-256 rejected
        let badHashCatalog = MacSpeechModelCatalog(
            identifier: "test",
            baseURL: URL(string: "https://example.com/models/")!,
            files: [MacSpeechModelCatalog.File(path: "a/b.bin", asset: "a__b.bin", byteCount: 12, sha256: "not-a-hash")]
        )
        XCTAssertThrowsError(try badHashCatalog.validate())
    }

    func testInstallerRangeDownloadResumeSkipAnd200Fallback() async throws {
        let tempRoot = FileManager.default.temporaryDirectory
            .appendingPathComponent("mac-speech-installer-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: tempRoot) }

        let dataA = Data((0..<100).map { UInt8($0 % 251) })
        let dataB = Data((0..<60).map { UInt8(($0 * 7) % 251) })
        let catalog = MacSpeechModelCatalog(
            identifier: "test-bundle",
            baseURL: URL(string: "https://mac-speech-models.test/release/")!,
            files: [
                .init(path: "SileroVAD/a.bin", asset: "SileroVAD/a.bin", byteCount: Int64(dataA.count), sha256: Self.sha256(dataA)),
                .init(path: "ReDimNet2Plus/b.bin", asset: "ReDimNet2Plus/b.bin", byteCount: Int64(dataB.count), sha256: Self.sha256(dataB)),
            ]
        )

        // Pre-seed a partial file for asset A (first 40 bytes) to verify Range resume!
        let staging = tempRoot.appendingPathComponent(".downloads", isDirectory: true)
        try FileManager.default.createDirectory(at: staging, withIntermediateDirectories: true)
        try dataA.prefix(40).write(to: staging.appendingPathComponent("SileroVAD__a.bin.partial"))

        MockModelURLProtocol.reset(assets: [
            "SileroVAD/a.bin": .init(data: dataA, ignoreRange: false, overrideStatusCode: nil),
            "ReDimNet2Plus/b.bin": .init(data: dataB, ignoreRange: true, overrideStatusCode: nil),
        ])

        let installer = try MacSpeechModelInstaller(
            catalog: catalog,
            modelsRoot: tempRoot,
            session: Self.makeSession(),
            rangeBytes: 32,
            minimumFreeHeadroomBytes: 0,
            maxChunkAttempts: 1
        )

        final class InstalledRecorder: @unchecked Sendable {
            private let lock = NSLock()
            private var paths: [String] = []
            func append(_ path: String) {
                lock.lock(); paths.append(path); lock.unlock()
            }
            func snapshot() -> [String] {
                lock.lock(); defer { lock.unlock() }; return paths
            }
        }
        let recorder = InstalledRecorder()
        try await installer.install(
            onProgress: { _ in },
            onFileInstalled: { path in
                recorder.append(path)
            }
        )

        XCTAssertEqual(recorder.snapshot(), ["SileroVAD/a.bin", "ReDimNet2Plus/b.bin"])
        XCTAssertEqual(try Data(contentsOf: tempRoot.appendingPathComponent("SileroVAD/a.bin")), dataA)
        XCTAssertEqual(try Data(contentsOf: tempRoot.appendingPathComponent("ReDimNet2Plus/b.bin")), dataB)

        // Verify Range resumed from byte 40 for asset A (40-71, 72-99) and accepted 200 full body for asset B
        let reqs = MockModelURLProtocol.recordedRequests()
        XCTAssertEqual(reqs.filter { $0.path == "SileroVAD/a.bin" }.map(\.range), ["bytes=40-71", "bytes=72-99"])
        XCTAssertEqual(reqs.filter { $0.path == "ReDimNet2Plus/b.bin" }.count, 1)

        // Running install a second time must skip all verified files with zero HTTP requests
        MockModelURLProtocol.reset(assets: [:])
        try await installer.install()
        XCTAssertTrue(MockModelURLProtocol.recordedRequests().isEmpty)
    }

    func testInstallerRejectsCorruptChecksumAndCleansPartial() async throws {
        let tempRoot = FileManager.default.temporaryDirectory
            .appendingPathComponent("mac-speech-corrupt-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: tempRoot) }

        let goodData = Data("expected-content-12345".utf8)
        let badData = Data("corrupted-content-9999".utf8)
        let catalog = MacSpeechModelCatalog(
            identifier: "test-corrupt",
            baseURL: URL(string: "https://mac-speech-models.test/release/")!,
            files: [
                .init(path: "MOSSCoreML/x.bin", asset: "MOSSCoreML__x.bin", byteCount: Int64(goodData.count), sha256: Self.sha256(goodData)),
            ]
        )

        MockModelURLProtocol.reset(assets: [
            "MOSSCoreML__x.bin": .init(data: badData, ignoreRange: true, overrideStatusCode: nil),
        ])

        let installer = try MacSpeechModelInstaller(
            catalog: catalog,
            modelsRoot: tempRoot,
            session: Self.makeSession(),
            rangeBytes: 64,
            minimumFreeHeadroomBytes: 0,
            maxChunkAttempts: 1
        )

        do {
            try await installer.install()
            XCTFail("Expected fileMismatch error")
        } catch let err as MacSpeechModelInstallerError {
            XCTAssertEqual(err, .fileMismatch("MOSSCoreML/x.bin"))
        }

        XCTAssertFalse(FileManager.default.fileExists(atPath: tempRoot.appendingPathComponent("MOSSCoreML/x.bin").path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: tempRoot.appendingPathComponent(".downloads/MOSSCoreML__x.bin.partial").path))
    }

    func testInstallerFailsOverAcrossMirrorsAndSticksToHealthyMirror() async throws {
        let tempRoot = FileManager.default.temporaryDirectory
            .appendingPathComponent("mac-speech-mirror-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: tempRoot) }

        let dataA = Data((0..<80).map { UInt8(($0 * 3) % 251) })
        let dataB = Data((0..<50).map { UInt8(($0 * 11) % 251) })
        let primaryURL = URL(string: "https://primary.mac-speech-models.test/release/")!
        let mirrorURL = URL(string: "https://mirror.mac-speech-models.test/release/")!
        let catalog = MacSpeechModelCatalog(
            identifier: "test-mirror",
            baseURL: primaryURL,
            fallbackBaseURLs: [mirrorURL],
            files: [
                .init(path: "SileroVAD/a.bin", asset: "SileroVAD/a.bin", byteCount: Int64(dataA.count), sha256: Self.sha256(dataA)),
                .init(path: "ReDimNet2Plus/b.bin", asset: "ReDimNet2Plus/b.bin", byteCount: Int64(dataB.count), sha256: Self.sha256(dataB)),
            ]
        )

        MockModelURLProtocol.reset(
            assets: [:],
            hostAssets: [
                "primary.mac-speech-models.test": [
                    "SileroVAD/a.bin": .init(data: Data(), ignoreRange: false, overrideStatusCode: 503),
                    "ReDimNet2Plus/b.bin": .init(data: Data(), ignoreRange: false, overrideStatusCode: 503),
                ],
                "mirror.mac-speech-models.test": [
                    "SileroVAD/a.bin": .init(data: dataA, ignoreRange: false, overrideStatusCode: nil),
                    "ReDimNet2Plus/b.bin": .init(data: dataB, ignoreRange: false, overrideStatusCode: nil),
                ],
            ]
        )

        final class HostRecorder: @unchecked Sendable {
            private let lock = NSLock()
            private var hosts: [String] = []
            func append(_ host: String) {
                lock.lock(); hosts.append(host); lock.unlock()
            }
            func snapshot() -> [String] {
                lock.lock(); defer { lock.unlock() }; return hosts
            }
        }
        let hosts = HostRecorder()

        let installer = try MacSpeechModelInstaller(
            catalog: catalog,
            modelsRoot: tempRoot,
            source: .official,
            session: Self.makeSession(),
            rangeBytes: 40,
            minimumFreeHeadroomBytes: 0,
            maxChunkAttempts: 1
        )

        try await installer.install(onProgress: { progress in
            if !progress.sourceHost.isEmpty {
                hosts.append(progress.sourceHost)
            }
        })

        XCTAssertEqual(try Data(contentsOf: tempRoot.appendingPathComponent("SileroVAD/a.bin")), dataA)
        XCTAssertEqual(try Data(contentsOf: tempRoot.appendingPathComponent("ReDimNet2Plus/b.bin")), dataB)

        // Primary failed once on first chunk of asset A; all subsequent chunks including asset B must stick to mirror.
        let reqs = MockModelURLProtocol.recordedRequests()
        XCTAssertEqual(reqs.filter { $0.host == "primary.mac-speech-models.test" }.count, 1)
        XCTAssertEqual(reqs.filter { $0.host == "mirror.mac-speech-models.test" && $0.path == "ReDimNet2Plus/b.bin" }.count, 2)
        XCTAssertTrue(hosts.snapshot().contains("mirror.mac-speech-models.test"))
    }

    func testInstallerFallsBackToMirrorWhenPrimaryServesCorruptChecksum() async throws {
        let tempRoot = FileManager.default.temporaryDirectory
            .appendingPathComponent("mac-speech-corrupt-fallback-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: tempRoot) }

        let goodData = Data("expected-valid-payload-123456".utf8)
        let badData = Data("tampered-wrong-payload-999999".utf8)
        let catalog = MacSpeechModelCatalog(
            identifier: "test-corrupt-fallback",
            baseURL: URL(string: "https://primary.mac-speech-models.test/release/")!,
            fallbackBaseURLs: [URL(string: "https://mirror.mac-speech-models.test/release/")!],
            files: [
                .init(path: "MOSSCoreML/x.bin", asset: "MOSSCoreML/x.bin", byteCount: Int64(goodData.count), sha256: Self.sha256(goodData)),
            ]
        )

        MockModelURLProtocol.reset(
            assets: [:],
            hostAssets: [
                "primary.mac-speech-models.test": [
                    "MOSSCoreML/x.bin": .init(data: badData, ignoreRange: true, overrideStatusCode: nil),
                ],
                "mirror.mac-speech-models.test": [
                    "MOSSCoreML/x.bin": .init(data: goodData, ignoreRange: true, overrideStatusCode: nil),
                ],
            ]
        )

        let installer = try MacSpeechModelInstaller(
            catalog: catalog,
            modelsRoot: tempRoot,
            source: .official,
            session: Self.makeSession(),
            rangeBytes: 64,
            minimumFreeHeadroomBytes: 0,
            maxChunkAttempts: 1
        )

        try await installer.install()
        XCTAssertEqual(try Data(contentsOf: tempRoot.appendingPathComponent("MOSSCoreML/x.bin")), goodData)
    }

    func testCoreMLBundleManagerRejectsEmptyDirectoriesAndProvidesActionableError() throws {
        let tempRoot = FileManager.default.temporaryDirectory
            .appendingPathComponent("mac-speech-empty-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: tempRoot) }

        // Create empty .mlmodelc directories without weights/weight.bin
        try FileManager.default.createDirectory(at: tempRoot.appendingPathComponent("SileroVAD/SileroVAD.mlmodelc"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: tempRoot.appendingPathComponent("ReDimNet2Plus/ReDimNet2Plus.mlmodelc"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: tempRoot.appendingPathComponent("MOSSCoreML/MOSSAudioEncoder.mlmodelc"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: tempRoot.appendingPathComponent("MOSSCoreML/MOSSDecoder.mlmodelc"), withIntermediateDirectories: true)

        let mgr = CoreMLBundleManager(modelsRoot: tempRoot, idleEvictionSeconds: 0)
        XCTAssertFalse(mgr.sileroAvailable)
        XCTAssertFalse(mgr.redimnetAvailable)
        XCTAssertFalse(mgr.mossAvailable)
        XCTAssertFalse(mgr.audioSetAvailable)
        XCTAssertFalse(mgr.allAvailable)
        XCTAssertFalse(mgr.allCatalogModelsAvailable)
        XCTAssertFalse(mgr.status().allAvailable)
        XCTAssertFalse(mgr.status().allCatalogModelsAvailable)

        XCTAssertThrowsError(try mgr.getMOSS()) { error in
            XCTAssertTrue(error.localizedDescription.contains("prepare-mac-speech-models.py"))
        }
        XCTAssertThrowsError(try mgr.getReDimNet()) { error in
            XCTAssertTrue(error.localizedDescription.contains("prepare-mac-speech-models.py"))
        }
    }
}
