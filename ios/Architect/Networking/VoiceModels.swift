import Foundation

// Voice typing (Architect 2.2, docs/API.md "Voice typing"): the PC turns speech into text with
// whisper.cpp. The app records 16 kHz mono 16-bit audio and sends it about once a second; the PC
// answers with the text so far.

/// Status.voice: what the microphone button can do on this PC.
struct VoiceStatus: Decodable, Equatable {
    var enabled = true
    /// "missing" (needs its one-time download), "installing", "ready", "failed" or "unavailable".
    var state = ""
    var message = ""
    var progress = 0.0
    var downloadMB = 0
    var model = ""
    var device = ""
    var running = false

    init() {}

    enum CodingKeys: String, CodingKey { case enabled, state, message, progress, downloadMB, model, device, running }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        enabled = c.value(.enabled, default: true)
        state = c.value(.state, default: "")
        message = c.value(.message, default: "")
        progress = c.value(.progress, default: 0.0)
        downloadMB = c.value(.downloadMB, default: 0)
        model = c.value(.model, default: "")
        device = c.value(.device, default: "")
        running = c.value(.running, default: false)
    }
}

/// The answer of POST /api/dictation and of every piece of audio.
struct DictationResult: Decodable, Equatable {
    var id = ""
    var text = ""
    var partial = ""
    var seconds = 0.0
    /// The language the PC hears ("en", "es", ...), once it knows; "" before.
    var language = ""

    init() {}

    enum CodingKeys: String, CodingKey { case id, text, partial, seconds, language }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.value(.id, default: "")
        text = c.value(.text, default: "")
        partial = c.value(.partial, default: "")
        seconds = c.value(.seconds, default: 0.0)
        language = c.value(.language, default: "")
    }
}

/// Status.speech: Architect's voice on this PC (Architect 2.2), for voice conversations and "Read aloud".
struct SpeechStatus: Decodable, Equatable {
    var enabled = true
    /// "missing" (needs its one-time download), "installing", "ready", "failed" or "unavailable".
    var state = ""
    var message = ""
    var progress = 0.0
    var downloadMB = 0

    init() {}

    enum CodingKeys: String, CodingKey { case enabled, state, message, progress, downloadMB }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        enabled = c.value(.enabled, default: true)
        state = c.value(.state, default: "")
        message = c.value(.message, default: "")
        progress = c.value(.progress, default: 0.0)
        downloadMB = c.value(.downloadMB, default: 0)
    }
}

/// One piece of audio: `seq` counts from 1, `audio` is base64 of 16-bit little-endian samples.
struct DictationAudioBody: Encodable {
    let seq: Int
    let audio: String
    let final: Bool
}

/// The words and small rules of voice typing, pure so ArchitectTests can check them.
enum VoiceText {
    static let micLabel = "Dictate"
    static let setupTitle = "Set up voice typing?"
    static let setupConfirm = "Download"
    static let off = "Voice typing is switched off on your PC (Settings → Voice)."
    static let denied = "Architect isn't allowed to use the microphone. Allow it in the Settings app → Architect → Microphone."
    static let starting = "Starting…"
    static let loadingModel = "Loading the voice model…"
    static let listening = "Listening…"
    static let finishing = "Writing it down…"
    static let ready = "Voice typing is ready. Tap the microphone and talk."
    static let tooLong = "Voice typing stops after 30 minutes. Your text is kept."

    static func setupMessage(_ mb: Int) -> String {
        let size = mb > 0 ? ", about \(megabytes(mb))" : ""
        return "Architect downloads a speech recognizer (whisper.cpp) and a voice model to your PC once\(size). Everything you say is turned into text on your PC and never leaves it."
    }

    static func installing(_ progress: Double) -> String {
        "Getting voice typing ready… \(Int((max(0, min(1, progress)) * 100).rounded()))%"
    }

    static func megabytes(_ mb: Int) -> String {
        mb >= 1000 ? String(format: "%.1f GB", Double(mb) / 1024) : "\(max(1, mb)) MB"
    }

    /// What a tap on the microphone does: "record", "setup", "wait", "off" or "unavailable".
    static func action(features: [String], voice: VoiceStatus?) -> String {
        guard features.contains("voice"), let voice else { return "unavailable" }
        if !voice.enabled { return "off" }
        switch voice.state {
        case "unavailable": return "unavailable"
        case "ready": return "record"
        case "installing": return "wait"
        default: return "setup"
        }
    }

    /// Is the microphone button shown at all?
    static func shown(features: [String], voice: VoiceStatus?) -> Bool {
        let a = action(features: features, voice: voice)
        return a != "unavailable" && a != "off"
    }

    /// Fixed text and the guess for what is being said now, with one space between.
    static func spoken(_ text: String, _ partial: String) -> String {
        let a = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let b = partial.trimmingCharacters(in: .whitespacesAndNewlines)
        if a.isEmpty { return b }
        if b.isEmpty { return a }
        return a + " " + b
    }

    /// The message box while someone speaks: what was typed before, then the spoken words.
    static func compose(before: String, spoken: String) -> String {
        guard !spoken.isEmpty else { return before }
        if before.isEmpty || before.last?.isWhitespace == true { return before + spoken }
        return before + " " + spoken
    }

    /// m:ss
    static func clock(_ seconds: Double) -> String {
        let s = max(0, Int(seconds))
        return String(format: "%d:%02d", s / 60, s % 60)
    }

    /// Loudness 0...1 of RMS `rms` (of samples in -1...1), for the meter.
    static func meter(rms: Float) -> Float {
        let db = 20 * log10(max(rms, 1e-9))
        return max(0, min(1, (db + 60) / 50))
    }
}
