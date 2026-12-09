import Foundation

/// Voice conversations and "Read aloud" (Architect 2.2), the parts without a microphone or a
/// speaker, so ArchitectTests can check them: what the conversation button does (from Status.voice
/// and Status.speech), cutting a reply into the sentences Architect says one after another while it
/// is still being written, and hearing when the person has started and finished talking. The
/// same rules as the web app (architect/web/assets/ui/talkstate.js).
enum TalkRules {
    static let feature = "talk"

    enum Words {
        static let talk = "Talk with Architect"
        static let setupTitle = "Set up voice conversations?"
        static let setupConfirm = "Download"
        static let ready = "Voice conversations are ready. Tap the sound-wave button and talk."
        static let off = "Voice conversations are switched off on your PC (Settings → Voice)."
        static let unavailable = "Voice conversations aren’t available on this PC."
        static let starting = "Starting…"
        static let listening = "Listening"
        static let listeningHint = "Talk whenever you like. Pause when you’re done."
        static let hold = "Hold to talk"
        static let holdHint = "Hold the circle while you talk."
        static let hearing = "Listening…"
        static let writing = "Writing it down…"
        static let thinking = "Thinking…"
        static let speaking = "Speaking"
        static let speakingHint = "Talk or tap to interrupt."
        static let tapHint = "Tap the circle to interrupt."
        static let holdInterrupt = "Hold the circle to interrupt and talk."
        static let holdLonger = "Hold the circle the whole time you talk."
        static let paused = "Paused"
        static let pausedHint = "The microphone is off."
        static let noModel = "Choose a model first."
        static let end = "End conversation"
        static let mute = "Pause the microphone"
        static let unmute = "Turn the microphone back on"
        static let interrupt = "Stop speaking"
        static let sendNow = "Send now"
        static let notHeard = "Architect didn’t catch that. Try again."
        static let readSetupTitle = "Hear replies read aloud?"
        static let nothingToRead = "There is nothing to read aloud in this reply."
        static let readAloud = "Read aloud"
        static let stopReading = "Stop reading"
        static let speechFailed = "Architect couldn’t say that. Please try again."

        static func setupMessage(_ parts: String) -> String {
            "To talk with Architect, your PC downloads \(parts) once. Everything you say and everything Architect says stays on your PC."
        }

        static func readSetupMessage(_ mb: Int) -> String {
            let size = mb > 0 ? " of about \(VoiceText.megabytes(mb))" : ""
            return "Architect’s voice is a one-time download to your PC\(size). It speaks on your PC; nothing leaves it."
        }

        static func installing(_ progress: Double) -> String {
            "Getting voice conversations ready… \(percent(progress))%"
        }

        static func readInstalling(_ progress: Double) -> String {
            "Getting Architect’s voice ready… \(percent(progress))%"
        }

        private static func percent(_ progress: Double) -> Int {
            Int((max(0, min(1, progress)) * 100).rounded())
        }
    }

    // MARK: What the buttons do

    /// Does this PC have voice conversations, and is the button wanted?
    static func talkShown(features: [String], voice: VoiceStatus?, speech: SpeechStatus?) -> Bool {
        guard features.contains(feature), let voice, let speech else { return false }
        return speech.enabled && speech.state != "unavailable" && voice.enabled && voice.state != "unavailable"
    }

    /// What the conversation button does: "talk", "setup" (ask, then download what is missing),
    /// "wait" (a download is running), "off" or "unavailable".
    static func talkAction(features: [String], voice: VoiceStatus?, speech: SpeechStatus?) -> String {
        guard features.contains(feature), let voice, let speech else { return "unavailable" }
        if !speech.enabled || !voice.enabled { return "off" }
        if speech.state == "unavailable" || voice.state == "unavailable" { return "unavailable" }
        if speech.state == "ready" && voice.state == "ready" { return "talk" }
        if speech.state == "installing" || voice.state == "installing" { return "wait" }
        return "setup"
    }

    /// Is "Read aloud" offered on replies (Architect's voice is there, or can be downloaded)?
    static func readAloudShown(features: [String], speech: SpeechStatus?) -> Bool {
        guard features.contains(feature), let speech else { return false }
        return speech.enabled && speech.state != "unavailable"
    }

    /// What "Read aloud" does: "speak", "setup", "wait", "off" or "unavailable".
    static func speechAction(features: [String], speech: SpeechStatus?) -> String {
        guard features.contains(feature), let speech else { return "unavailable" }
        if !speech.enabled { return "off" }
        switch speech.state {
        case "unavailable": return "unavailable"
        case "ready": return "speak"
        case "installing": return "wait"
        default: return "setup"
        }
    }

    /// A download a conversation still needs: "voice" (voice typing) or "speech" (Architect's voice).
    struct Part: Equatable {
        let what: String
        let mb: Int
    }

    static func missingParts(voice: VoiceStatus?, speech: SpeechStatus?) -> [Part] {
        var out: [Part] = []
        let v = voice ?? VoiceStatus()
        let s = speech ?? SpeechStatus()
        if v.state != "ready" && v.state != "installing" {
            out.append(Part(what: "voice", mb: v.downloadMB))
        }
        if s.state != "ready" && s.state != "installing" {
            out.append(Part(what: "speech", mb: s.downloadMB))
        }
        return out
    }

    /// "voice typing (about 1.2 GB) and Architect’s voice (about 334 MB)"
    static func partsText(_ parts: [Part]) -> String {
        let items = parts.map { part -> String in
            let name = part.what == "voice" ? "voice typing" : "Architect’s voice"
            return part.mb > 0 ? "\(name) (about \(VoiceText.megabytes(part.mb)))" : name
        }
        guard let last = items.last else { return "" }
        if items.count == 1 { return last }
        return items.dropLast().joined(separator: ", ") + " and " + last
    }

    /// Progress 0...1 of the downloads that are running (both count).
    static func installProgress(voice: VoiceStatus?, speech: SpeechStatus?) -> Double {
        var parts: [Double] = []
        if let voice, voice.state == "installing" { parts.append(voice.progress) }
        if let speech, speech.state == "installing" { parts.append(speech.progress) }
        guard !parts.isEmpty else { return 0 }
        return parts.reduce(0, +) / Double(parts.count)
    }

    // MARK: What is said

    private static let abbreviations: Set<String> = ["mr", "mrs", "ms", "dr", "st", "vs", "etc", "e.g", "i.e", "no", "fig", "approx", "jr", "sr", "prof", "mt"]
    private static let closers: Set<Character> = ["\"", "”", "’", "'", ")", "]", "*", "_"]
    /// A sentence that never ends is cut at a comma or a space before this.
    static let maxSentence = 360

    /// Text without its code: closed ``` blocks become a paragraph break; an open one (still being
    /// written) ends the text there.
    static func withoutCode(_ text: String) -> (text: String, open: Bool) {
        var out: [Substring] = []
        var inFence = false
        for line in text.split(separator: "\n", omittingEmptySubsequences: false) {
            let trimmed = line.drop(while: { $0 == " " })
            let indent = line.count - trimmed.count
            if indent <= 3 && (trimmed.hasPrefix("```") || trimmed.hasPrefix("~~~")) {
                inFence.toggle()
                out.append("")
                continue
            }
            if !inFence {
                out.append(line)
            }
        }
        return (out.joined(separator: "\n"), inFence)
    }

    private static func speakable(_ s: String) -> Bool {
        s.unicodeScalars.contains { CharacterSet.letters.contains($0) || CharacterSet.decimalDigits.contains($0) }
    }

    /// The sentences of a reply, in order, as Architect says them. `done`: the reply has ended (the
    /// last bit counts too); otherwise only sentences that are surely complete are returned, so
    /// the list only ever grows while the reply is being written: sentence n stays sentence n.
    static func sentences(_ text: String, done: Bool = false) -> [String] {
        let (plain, open) = withoutCode(text)
        let src = Array(plain)
        var out: [String] = []
        var start = 0
        func push(_ end: Int) {
            let piece = String(src[start..<end])
                .components(separatedBy: .whitespacesAndNewlines)
                .filter { !$0.isEmpty }
                .joined(separator: " ")
            if !piece.isEmpty && speakable(piece) {
                out.append(piece)
            }
            start = end
        }
        var i = 0
        while i < src.count {
            let ch = src[i]
            if ch == "\n" {
                push(i + 1)
                i += 1
                continue
            }
            if ch == "." || ch == "!" || ch == "?" || ch == "…" {
                var j = i + 1
                while j < src.count && (src[j] == "." || src[j] == "!" || src[j] == "?") { j += 1 }
                while j < src.count && closers.contains(src[j]) { j += 1 }
                if j >= src.count { break } // (the next character decides; it isn't there yet)
                if src[j].isWhitespace {
                    let sofar = String(src[start..<i]).trimmingCharacters(in: .whitespacesAndNewlines)
                    var word = String(sofar.split(whereSeparator: { $0.isWhitespace }).last ?? "").lowercased()
                    word = String(word.drop(while: { "(\"'“‘".contains($0) }))
                    // Not an end: "Dr.", "e.g.", "A.", and the "1." of a numbered list.
                    let single = word.count == 1 && word.first.map { $0 >= "a" && $0 <= "z" } == true
                    let number = !sofar.isEmpty && sofar.allSatisfy { $0.isASCII && $0.isNumber }
                    let abbreviation = ch == "." && (abbreviations.contains(word) || single || number)
                    if !abbreviation {
                        push(j)
                        i = j
                        continue
                    }
                }
                i = j
                continue
            }
            if i - start >= maxSentence {
                let piece = String(src[start..<i])
                let comma = piece.range(of: ", ", options: .backwards).map { piece.distance(from: piece.startIndex, to: $0.lowerBound) } ?? -1
                let semi = piece.range(of: "; ", options: .backwards).map { piece.distance(from: piece.startIndex, to: $0.lowerBound) } ?? -1
                let cut = max(comma, semi)
                let space = piece.lastIndex(of: " ").map { piece.distance(from: piece.startIndex, to: $0) } ?? -1
                let at = cut > maxSentence / 3 ? cut + 1 : space
                push(start + (at > 0 ? at : piece.count))
                continue
            }
            i += 1
        }
        if done && !open {
            push(src.count)
        }
        return out
    }

    /// The language of a reply when its letters say it ("zh", "el", "ru", ...), for reading it
    /// aloud with the right voice; "" (English, or the voice chosen on the PC) for Latin letters.
    static func scriptLanguage(_ text: String) -> String {
        var letters = 0, kana = 0, han = 0, greek = 0, arabic = 0, devanagari = 0, cyrillic = 0
        var ukrainian = false
        for scalar in text.unicodeScalars.prefix(2000) {
            guard CharacterSet.letters.contains(scalar) else { continue }
            letters += 1
            switch scalar.value {
            case 0x3040...0x30FF: kana += 1
            case 0x4E00...0x9FFF, 0x3400...0x4DBF, 0xF900...0xFAFF, 0x20000...0x2FA1F: han += 1
            case 0x0370...0x03FF, 0x1F00...0x1FFF: greek += 1
            case 0x0600...0x06FF, 0x0750...0x077F, 0x08A0...0x08FF, 0xFB50...0xFDFF, 0xFE70...0xFEFF: arabic += 1
            case 0x0900...0x097F: devanagari += 1
            case 0x0400...0x052F:
                cyrillic += 1
                if "іїєґІЇЄҐ".unicodeScalars.contains(scalar) { ukrainian = true }
            default: break
            }
        }
        guard letters > 0 else { return "" }
        func share(_ n: Int) -> Bool { Double(n) / Double(letters) >= 0.3 }
        if share(kana) { return "" } // Japanese: no voice for it yet
        if share(han) { return "zh" }
        if share(greek) { return "el" }
        if share(arabic) { return "ar" }
        if share(devanagari) { return "hi" }
        if share(cyrillic) { return ukrainian ? "uk" : "ru" }
        return ""
    }

    /// The orb's size for a loudness 0...1 (calm when quiet, a gentle swell when loud).
    static func orbScale(_ level: Double) -> Double {
        let x = max(0, min(1, level))
        return 1 + 0.28 * x * x
    }
}

/// Hears when someone starts and stops talking, from the loudness the microphone reports about 20
/// times a second (`VoiceText.meter`: 0...1, speech is about 0.4 to 0.8, a quiet room under 0.2).
/// It learns how loud the room is while nobody talks.
///
/// `feed(level, ms)` returns `.start` when speech begins, `.end` when the turn is over (speech,
/// then `silenceMs` of quiet, or `maxMs` of talking), or `.none`. `strict`: while Architect speaks,
/// only clear, sustained speech counts (its own voice can reach the microphone).
struct TurnDetector {
    enum Event: Equatable { case none, start, end }

    var silenceMs = 1200.0
    var minSpeechMs = 250.0
    var maxMs = 90000.0
    var strict = false

    private(set) var noise = 0.15
    private(set) var talking = false
    private var loudMs = 0.0
    private var quietMs = 0.0
    private var talkedMs = 0.0
    private var last: Double? = nil

    init(silenceMs: Double = 1200, minSpeechMs: Double = 250, maxMs: Double = 90000, strict: Bool = false) {
        self.silenceMs = silenceMs
        self.minSpeechMs = minSpeechMs
        self.maxMs = maxMs
        self.strict = strict
    }

    mutating func reset() {
        noise = 0.15
        loudMs = 0
        quietMs = 0
        talking = false
        talkedMs = 0
        last = nil
    }

    var threshold: Double {
        strict ? max(0.55, noise + 0.3) : max(0.32, noise + 0.14)
    }

    mutating func feed(_ level: Double, at now: Double) -> Event {
        let dt = last.map { max(0, min(500, now - $0)) } ?? 50
        last = now
        let loud = level >= threshold
        if !talking {
            if !loud {
                noise = noise * 0.97 + min(level, 0.5) * 0.03
            }
            loudMs = loud ? loudMs + dt : max(0, loudMs - dt * 2)
            if loudMs >= (strict ? max(minSpeechMs, 350) : minSpeechMs) {
                talking = true
                quietMs = 0
                talkedMs = loudMs
                return .start
            }
            return .none
        }
        talkedMs += dt
        quietMs = loud ? 0 : quietMs + dt
        if quietMs >= silenceMs || talkedMs >= maxMs {
            talking = false
            loudMs = 0
            return .end
        }
        return .none
    }
}
