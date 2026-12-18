import Foundation

/// Transport boundary for Live-compatible backends and deterministic replay.
@MainActor public protocol LiveTransport: AnyObject, Sendable {
    var events: AsyncStream<GeminiLive.Event> { get }
    func connect()
    func close(_ reason: String?)
    func sendFrame(_ jpeg: Data, text: String?, turnComplete: Bool)
    func sendAudio(_ pcm: Data)
    func sendText(_ text: String)
    func respond(id: String, output: String, frame: Data?)
}

/// Upstream event contract. MoMo supplies the transport and receives audio on the phone.
public enum GeminiLive {
    public enum Event: Sendable {
        case ready
        case toolCall(id: String, commands: String, observationID: String)
        case speech(String)
        /// Model voice: 16-bit mono PCM at 24 kHz.
        case audio(Data)
        /// What the user said (input transcription).
        case heard(String)
        /// The user started talking over the model: stop playback.
        case cancelled([String])
        case interrupted
        case turnComplete
        case closed(String)
    }

}
