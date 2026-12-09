import CryptoKit
import Foundation

/// Native relay-e2e/v1 initiator. Wire format and attribution: docs/implementation/relay-access.md.
struct RelayCipher {
    static let protocolName = "relay-e2e/v1"
    private let privateKey = P256.KeyAgreement.PrivateKey()
    private let nonce = SymmetricKey(size: .bits128).withUnsafeBytes { Data($0) }
    private let code: String
    private var sendKey: SymmetricKey?
    private var receiveKey: SymmetricKey?
    private var sent: UInt64 = 0
    private var received: UInt64?

    init(code: String) { self.code = code }

    static func routingToken(code: String) -> String {
        let key = HKDF<SHA256>.deriveKey(inputKeyMaterial: SymmetricKey(data: Data(code.utf8)),
            salt: Data((protocolName + "/routing").utf8), info: Data(), outputByteCount: 16)
        return key.withUnsafeBytes { Data($0).relayBase64URL }
    }

    func hello() -> RelayFrame {
        RelayFrame(t: "hi", epk: privateKey.publicKey.x963Representation.relayBase64URL, n: nonce.relayBase64URL)
    }

    mutating func accept(_ frame: RelayFrame) throws -> RelayFrame {
        guard sendKey == nil, frame.t == "hi", let epk = frame.epk, let n = frame.n, let cr = frame.cr,
              let publicData = Data(relayBase64URL: epk), publicData.count == 65,
              let peerNonce = Data(relayBase64URL: n), peerNonce.count == 16,
              let confirmation = Data(relayBase64URL: cr), confirmation.count == 32 else { throw RelayError.authentication }
        let peer = try P256.KeyAgreement.PublicKey(x963Representation: publicData)
        let secret = try privateKey.sharedSecretFromKeyAgreement(with: peer)
        let transcript = Data(SHA256.hash(data: Data(Self.protocolName.utf8) + privateKey.publicKey.x963Representation + publicData + nonce + peerNonce))
        func key(_ label: String) -> SymmetricKey {
            secret.hkdfDerivedSymmetricKey(using: SHA256.self, salt: Data(code.utf8), sharedInfo: Data((label + "|").utf8) + transcript, outputByteCount: 32)
        }
        let expected = key("confirm-r").withUnsafeBytes { Data($0) }
        var difference: UInt8 = 0
        for (a, b) in zip(expected, confirmation) { difference |= a ^ b }
        guard difference == 0 else { throw RelayError.authentication }
        sendKey = key("c2s"); receiveKey = key("s2c")
        return RelayFrame(t: "ok", ci: key("confirm-i").withUnsafeBytes { Data($0).relayBase64URL })
    }

    mutating func seal(_ frame: RelayFrame) throws -> Data {
        guard let sendKey, sent < UInt64.max else { throw RelayError.protocolFailure }
        var bigEndian = sent.bigEndian
        let iv = Data(repeating: 0, count: 4) + withUnsafeBytes(of: &bigEndian) { Data($0) }
        sent += 1
        let box = try AES.GCM.seal(JSONEncoder().encode(frame), using: sendKey, nonce: AES.GCM.Nonce(data: iv))
        return iv + box.ciphertext + box.tag
    }

    mutating func open(_ data: Data) throws -> RelayFrame {
        guard let receiveKey, data.count >= 28, data.prefix(4) == Data(repeating: 0, count: 4) else { throw RelayError.protocolFailure }
        let counter = data.dropFirst(4).prefix(8).reduce(UInt64(0)) { ($0 << 8) | UInt64($1) }
        guard received == nil || counter > received! else { throw RelayError.protocolFailure }
        let box = try AES.GCM.SealedBox(combined: data)
        let plain = try AES.GCM.open(box, using: receiveKey)
        received = counter
        return try JSONDecoder().decode(RelayFrame.self, from: plain)
    }
}

/// Native relay-e2e/v1 responder (Mac host side), wire-compatible with `RelayCipher` and `relay_crypto.py`.
public struct RelayResponderCipher: Sendable {
    private let code: String
    private var receiveKey: SymmetricKey?
    private var sendKey: SymmetricKey?
    private var expectedClientConfirmation: Data?
    public private(set) var isReady = false
    private var sent: UInt64 = 0
    private var received: UInt64?

    public init(code: String) { self.code = code }

    public static func routingToken(code: String) -> String {
        RelayCipher.routingToken(code: code)
    }

    public static func tokenHash(code: String) -> String {
        let token = routingToken(code: code)
        return SHA256.hash(data: Data(token.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    public mutating func handshake(_ frame: RelayFrame) throws -> RelayFrame? {
        guard !isReady else { throw RelayError.protocolFailure }
        if receiveKey == nil && frame.t == "hi" {
            guard let epk = frame.epk, let n = frame.n,
                  let peerPublicData = Data(relayBase64URL: epk), peerPublicData.count == 65,
                  let peerNonce = Data(relayBase64URL: n), peerNonce.count == 16 else {
                throw RelayError.authentication
            }
            let privateKey = P256.KeyAgreement.PrivateKey()
            let ownPublicData = privateKey.publicKey.x963Representation
            let ownNonce = SymmetricKey(size: .bits128).withUnsafeBytes { Data($0) }
            let peerPublic = try P256.KeyAgreement.PublicKey(x963Representation: peerPublicData)
            let secret = try privateKey.sharedSecretFromKeyAgreement(with: peerPublic)
            let transcript = Data(SHA256.hash(
                data: Data(RelayCipher.protocolName.utf8) + peerPublicData + ownPublicData + peerNonce + ownNonce
            ))
            func derive(_ label: String) -> SymmetricKey {
                secret.hkdfDerivedSymmetricKey(
                    using: SHA256.self,
                    salt: Data(code.utf8),
                    sharedInfo: Data((label + "|").utf8) + transcript,
                    outputByteCount: 32
                )
            }
            receiveKey = derive("c2s")
            sendKey = derive("s2c")
            expectedClientConfirmation = derive("confirm-i").withUnsafeBytes { Data($0) }
            let confirmR = derive("confirm-r").withUnsafeBytes { Data($0) }
            return RelayFrame(
                t: "hi",
                epk: ownPublicData.relayBase64URL,
                n: ownNonce.relayBase64URL,
                cr: confirmR.relayBase64URL
            )
        }
        if receiveKey != nil && frame.t == "ok" {
            guard let ci = frame.ci,
                  let clientConfirmation = Data(relayBase64URL: ci),
                  let expected = expectedClientConfirmation,
                  clientConfirmation.count == expected.count else {
                throw RelayError.authentication
            }
            var diff: UInt8 = 0
            for (a, b) in zip(clientConfirmation, expected) { diff |= a ^ b }
            guard diff == 0 else { throw RelayError.authentication }
            isReady = true
            expectedClientConfirmation = nil
            return nil
        }
        throw RelayError.protocolFailure
    }

    public mutating func seal(_ frame: RelayFrame) throws -> Data {
        guard isReady, let sendKey, sent < UInt64.max else { throw RelayError.protocolFailure }
        var bigEndian = sent.bigEndian
        let iv = Data(repeating: 0, count: 4) + withUnsafeBytes(of: &bigEndian) { Data($0) }
        sent += 1
        let box = try AES.GCM.seal(JSONEncoder().encode(frame), using: sendKey, nonce: AES.GCM.Nonce(data: iv))
        return iv + box.ciphertext + box.tag
    }

    public mutating func open(_ data: Data) throws -> RelayFrame {
        guard isReady, let receiveKey, data.count >= 28, data.prefix(4) == Data(repeating: 0, count: 4) else {
            throw RelayError.protocolFailure
        }
        let counter = data.dropFirst(4).prefix(8).reduce(UInt64(0)) { ($0 << 8) | UInt64($1) }
        guard received == nil || counter > received! else { throw RelayError.protocolFailure }
        let box = try AES.GCM.SealedBox(combined: data)
        let plain = try AES.GCM.open(box, using: receiveKey)
        received = counter
        return try JSONDecoder().decode(RelayFrame.self, from: plain)
    }
}

public struct RelayFrame: Codable, Sendable {
    public var t: String
    public var id: String? = nil
    public var epk: String? = nil
    public var n: String? = nil
    public var cr: String? = nil
    public var ci: String? = nil
    public var method: String? = nil
    public var path: String? = nil
    public var headers: [String: String]? = nil
    public var b: String? = nil
    public var status: Int? = nil
    public var message: String? = nil

    public init(
        t: String,
        id: String? = nil,
        epk: String? = nil,
        n: String? = nil,
        cr: String? = nil,
        ci: String? = nil,
        method: String? = nil,
        path: String? = nil,
        headers: [String: String]? = nil,
        b: String? = nil,
        status: Int? = nil,
        message: String? = nil
    ) {
        self.t = t
        self.id = id
        self.epk = epk
        self.n = n
        self.cr = cr
        self.ci = ci
        self.method = method
        self.path = path
        self.headers = headers
        self.b = b
        self.status = status
        self.message = message
    }
}

extension Data {
    var relayBase64URL: String { base64EncodedString().replacingOccurrences(of: "+", with: "-").replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: "=", with: "") }
    init?(relayBase64URL value: String) {
        self.init(base64Encoded: value.replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/") + String(repeating: "=", count: (4 - value.count % 4) % 4))
    }
}

public enum RelayError: Error, LocalizedError, TransientTransportError {
    case invalidConfiguration, authentication, protocolFailure, requestTooLarge, unavailable
    public var isTransientTransportFailure: Bool { self == .unavailable || self == .protocolFailure }
    public var errorDescription: String? {
        switch self {
        case .invalidConfiguration: "中继配置无效，请重新扫描 Mac 配对码。"
        case .authentication: "中继加密验证失败，请重新配对。"
        case .protocolFailure: "中继加密连接异常，正在自动重连。"
        case .requestTooLarge: "此请求超过中继的 8 MB 限制。"
        case .unavailable: "暂时无法通过中继连接 Mac，请稍后重试。"
        }
    }
}
