import AVFoundation
import Foundation
import Observation
import UIKit

/// A voice conversation on the iPhone (Architect 2.2): talk with Architect and hear it answer, like the
/// voice mode of the Claude app, all of it on the PC. The same as the web app's ui/talk.js.
///
/// The microphone stays open for the whole conversation. A turn starts when the person starts
/// talking (TurnDetector) or holds the circle, and is written down on the PC like voice typing (a
/// dictation); a pause ends it. It is sent as a message marked "spoken" (the PC asks the model for
/// a short answer that sounds natural read aloud), and the reply is said sentence by sentence while
/// it is still being written (Speaker). Talking while Architect speaks stops it, when Settings → Voice
/// on the PC allows that. Architect's voice plays through the same audio engine as the microphone, so
/// the iPhone takes its echo out of what the microphone hears.
///
/// The conversation is also the chat: what was said and answered stays there as text.
@MainActor
@Observable
final class TalkController {
    enum Phase: Equatable { case off, starting, listening, hearing, writing, thinking, speaking, paused }

    private(set) var phase: Phase = .off
    private(set) var muted = false
    /// Push to talk (Settings → Voice on the PC): the circle is held while talking.
    private(set) var push = false
    private(set) var holding = false
    /// Talking over Architect stops it (Settings → Voice on the PC).
    private(set) var interruptOn = true
    /// The end of what is being heard, while a turn is heard and written down.
    private(set) var caption = ""
    /// A short note in place of the hint (Architect didn't catch that, something went wrong).
    private(set) var note = ""
    /// Loudness 0...1 for the circle: the person's voice while listening, Architect's while it speaks.
    private(set) var level = 0.0

    var active: Bool { phase != .off }

    static let prerollMs = 700.0 // audio kept from before speech was heard, so its first word isn't cut off
    static let holdPrerollMs = 250.0
    static let interruptPrerollMs = 500.0
    static let silenceMs = 1300.0 // a pause this long ends a turn (hands-free)
    static let maxTurnMs = 120_000.0
    static let maxHoldSeconds = 600.0
    static let minHoldMs = 350.0 // a shorter press is a tap, not a turn
    static let afterSpeechMs = 350.0 // the room settles after Architect has spoken before it listens again
    static let waitIdleMs = 6000.0 // a reply that was talked over has this long to end before the next turn goes
    static let noteSeconds = 4.5
    nonisolated static let captionChars = 140

    @ObservationIgnored private weak var app: AppModel?
    @ObservationIgnored private weak var chat: ChatController?
    @ObservationIgnored private var engine: AVAudioEngine?
    @ObservationIgnored private var speaker: Speaker?
    @ObservationIgnored private var detector = TurnDetector(silenceMs: TalkController.silenceMs, maxMs: TalkController.maxTurnMs)
    @ObservationIgnored private var preroll: [Data] = []
    @ObservationIgnored private var prerollBytes = 0
    @ObservationIgnored private var turn: TalkTurn?
    @ObservationIgnored private var reply: Reply?
    /// The language the person speaks (from the dictation), for Architect's voice.
    @ObservationIgnored private var language = ""
    /// A language Architect's voice can't say (or the voice is missing): answers are text only.
    @ObservationIgnored private var voiceless: String? = nil
    @ObservationIgnored private var quietUntil = 0.0
    @ObservationIgnored private var holdAt = 0.0
    @ObservationIgnored private var noteTask: Task<Void, Never>?
    @ObservationIgnored private var observers: [NSObjectProtocol] = []

    /// The reply being said.
    private final class Reply {
        var id = ""
        var said = 0
        var done = false
    }

    private static func now() -> Double {
        ProcessInfo.processInfo.systemUptime * 1000
    }

    // MARK: Start and end

    /// Starts a conversation in `chat` (made with the first turn when it is new).
    func start(app: AppModel, chat: ChatController) async {
        guard phase == .off, let api = app.api else { return }
        self.app = app
        self.chat = chat
        muted = false
        holding = false
        reply = nil
        turn = nil
        language = ""
        voiceless = nil
        note = ""
        caption = ""
        level = 0
        preroll = []
        prerollBytes = 0
        quietUntil = 0
        detector = TurnDetector(silenceMs: Self.silenceMs, maxMs: Self.maxTurnMs)
        push = app.talkMode == "push"
        interruptOn = app.talkInterrupt
        chat.stopReading()
        setPhase(.starting)

        // Wake the PC's parts while the microphone starts: voice typing (a dictation opened and
        // closed again loads its model) and Architect's voice.
        Task {
            try? await api.call("POST", "/api/speech/warm")
        }
        Task {
            if let opened = try? await api.send(DictationResult.self, "POST", "/api/dictation", body: EmptyBody()), !opened.id.isEmpty {
                try? await api.call("DELETE", "/api/dictation/\(opened.id)")
            }
        }
        // The PC's Settings → Voice may have changed since the app last asked.
        await app.loadSettings()
        guard phase == .starting else { return }
        push = app.talkMode == "push"
        interruptOn = app.talkInterrupt

        guard await Self.microphoneAllowed() else {
            end()
            app.showToast(VoiceText.denied, icon: "mic.slash", isError: true, seconds: 6)
            return
        }
        guard phase == .starting else { return }
        do {
            try startAudio(api: api)
        } catch {
            end()
            app.showToast(Self.describe(error), icon: "mic.slash", isError: true, seconds: 6)
            return
        }
        UIApplication.shared.isIdleTimerDisabled = true
        chat.onReply = { [weak self] message, finished in
            self?.onReply(message, finished)
        }
        watch()
        listen()
    }

    /// Ends the conversation (what was said stays in the chat).
    func end() {
        guard phase != .off else { return }
        phase = .off
        turn?.cancel()
        turn = nil
        reply = nil
        holding = false
        muted = false
        noteTask?.cancel()
        noteTask = nil
        note = ""
        caption = ""
        level = 0
        if let speaker {
            speaker.onState = nil
            speaker.onLevel = nil
            speaker.onError = nil
            speaker.close()
        }
        speaker = nil
        if let engine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
        }
        engine = nil
        for observer in observers {
            NotificationCenter.default.removeObserver(observer)
        }
        observers = []
        chat?.onReply = nil
        chat = nil
        UIApplication.shared.isIdleTimerDisabled = false
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    /// The PC's status changed: a conversation needs both of its parts ready.
    func statusChanged(action: String, message: String) {
        guard active, phase != .starting, action != "talk" else { return }
        end()
        let words = action == "off" ? TalkRules.Words.off : (message.isEmpty ? TalkRules.Words.unavailable : message)
        app?.showToast(words, icon: "waveform", isError: action != "off")
    }

    // MARK: The buttons

    /// The circle was tapped (hands-free): interrupts Architect, sends what was said, or turns the
    /// microphone back on.
    func orbTapped() {
        guard active, !push else { return }
        switch phase {
        case .speaking, .thinking:
            interrupt()
            quietUntil = Self.now() + Self.afterSpeechMs
        case .hearing:
            Task { await endTurn() }
        case .paused:
            toggleMute()
        default:
            break
        }
    }

    /// Push to talk: the circle is held.
    func holdDown() {
        guard active, !holding, push, phase != .starting, phase != .writing else { return }
        holding = true
        holdAt = Self.now()
        if phase == .speaking || phase == .thinking {
            interrupt()
        }
        if muted {
            toggleMute()
        }
        if turn == nil {
            beginTurn(prerollMs: Self.holdPrerollMs)
        }
    }

    /// Push to talk: the circle was let go.
    func holdUp() {
        guard holding else { return }
        holding = false
        if phase == .hearing {
            Task { await endTurn() }
        }
    }

    func toggleMute() {
        guard active, phase != .starting else { return }
        muted.toggle()
        if muted {
            turn?.cancel()
            turn = nil
            if phase == .listening || phase == .hearing {
                setPhase(.paused)
            }
        } else {
            detector.reset()
            if phase == .paused {
                setPhase(.listening)
            }
        }
        level = 0
    }

    // MARK: Hearing

    private func onAudio(_ pcm: Data, _ loudness: Double) {
        guard active, phase != .starting else { return }
        if muted { return }
        if !pcm.isEmpty {
            preroll.append(pcm)
            prerollBytes += pcm.count
            let keep = Int(Self.prerollMs * 16) * 2
            while preroll.count > 1 && prerollBytes - preroll[0].count >= keep {
                prerollBytes -= preroll.removeFirst().count
            }
        }
        turn?.push(pcm)
        if phase == .listening || phase == .hearing {
            level = loudness
        }
        if push {
            if let turn, turn.seconds >= Self.maxHoldSeconds {
                Task { await endTurn() }
            }
            return
        }
        let now = Self.now()
        if now < quietUntil { return }
        let overArchitect = phase == .speaking || phase == .thinking
        if overArchitect && !interruptOn { return }
        if !overArchitect && phase != .listening && phase != .hearing { return }
        switch detector.feed(loudness, at: now) {
        case .start:
            // (Over Architect's voice it takes longer to be sure it is the person: their first words
            // are in the last half second; before that the microphone may have heard Architect.)
            if overArchitect {
                interrupt()
            }
            if phase == .listening {
                beginTurn(prerollMs: overArchitect ? Self.interruptPrerollMs : Self.prerollMs)
            }
        case .end:
            if phase == .hearing {
                Task { await endTurn() }
            }
        case .none:
            break
        }
    }

    private func beginTurn(prerollMs: Double) {
        guard let api = app?.api else { return }
        let t = TalkTurn(api: api)
        t.onText = { [weak self, weak t] text in
            guard let self, let t, t === self.turn || self.phase == .writing else { return }
            self.caption = Self.tail(text)
        }
        t.onError = { [weak self, weak t] message in
            guard let self, let t, t === self.turn else { return }
            self.turn = nil
            t.cancel()
            self.showNote(message)
            self.listen()
        }
        turn = t
        // The audio from just before speech was heard (it holds the first syllables).
        let need = Int(prerollMs * 16) * 2
        var have = 0
        var from = preroll.count
        while from > 0 && have < need {
            from -= 1
            have += preroll[from].count
        }
        for piece in preroll[from...] {
            t.push(piece)
        }
        t.start()
        setPhase(.hearing)
    }

    private func endTurn() async {
        guard let t = turn else { return }
        turn = nil
        if push && Self.now() - holdAt < Self.minHoldMs {
            t.cancel()
            showNote(TalkRules.Words.holdLonger)
            listen()
            return
        }
        setPhase(.writing)
        let result = await t.finish()
        guard active, phase == .writing else { return }
        let text = result.text.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.isEmpty {
            showNote(result.error ?? TalkRules.Words.notHeard)
            listen()
            return
        }
        if !t.language.isEmpty {
            language = t.language
        }
        await sendTurn(text)
    }

    private func sendTurn(_ text: String) async {
        guard let app, app.hasModel else {
            showNote(TalkRules.Words.noModel)
            listen()
            return
        }
        let r = Reply()
        reply = r
        setPhase(.thinking)
        // A reply the person talked over may still be ending on the PC.
        let until = Self.now() + Self.waitIdleMs
        while chat?.isGenerating == true && Self.now() < until {
            try? await Task.sleep(nanoseconds: 100_000_000)
            guard active, reply === r else { return }
        }
        guard let chat else {
            end()
            return
        }
        let sent = await chat.sendSpoken(text) { [weak r] id in
            r?.id = id
        }
        guard active, reply === r else { return }
        if !sent {
            reply = nil
            listen()
        }
    }

    /// The person spoke over Architect (or tapped): it stops saying, and writing, this reply.
    private func interrupt() {
        reply = nil
        if phase == .speaking || phase == .thinking {
            setPhase(muted ? .paused : .listening)
        }
        speaker?.stop()
        if let chat, chat.isGenerating {
            Task { await chat.stop() }
        }
    }

    private func listen(afterSpeech: Bool = false) {
        guard active else { return }
        detector.reset()
        if afterSpeech {
            // (What the microphone heard while Architect spoke is not the person.)
            preroll = []
            prerollBytes = 0
            quietUntil = Self.now() + Self.afterSpeechMs
        }
        setPhase(muted ? .paused : .listening)
    }

    private func afterReply(_ r: Reply) {
        guard reply === r else { return }
        reply = nil
        listen(afterSpeech: true)
    }

    /// A reply in the chat changed (every piece of it, and its end). The one answering this
    /// conversation's turn is said, sentence by sentence.
    private func onReply(_ message: ChatMessage, _ finished: Bool) {
        guard active, let r = reply, !r.id.isEmpty, message.id == r.id, !r.done, let speaker else { return }
        let list = TalkRules.sentences(message.content, done: finished)
        if let voiceless, voiceless == language {
            r.said = list.count
        }
        while r.said < list.count {
            speaker.say(list[r.said], language: language)
            r.said += 1
        }
        guard finished else { return }
        r.done = true
        if !message.error.isEmpty && !message.wasStopped && message.content.isEmpty {
            showNote(message.error)
        }
        speaker.end()
        if !speaker.speaking {
            afterReply(r)
        }
    }

    // MARK: Words

    private func setPhase(_ next: Phase) {
        guard phase != next else { return }
        phase = next
        detector.strict = next == .speaking || next == .thinking
        if next != .hearing && next != .writing {
            caption = ""
        }
        if next != .listening && next != .hearing && next != .speaking {
            level = 0
        }
        let said: String?
        switch next {
        case .listening: said = push ? TalkRules.Words.hold : TalkRules.Words.listening
        case .thinking: said = TalkRules.Words.thinking
        case .speaking: said = TalkRules.Words.speaking
        case .paused: said = TalkRules.Words.paused
        default: said = nil
        }
        if let said, UIAccessibility.isVoiceOverRunning {
            UIAccessibility.post(notification: .announcement, argument: said)
        }
    }

    private func showNote(_ text: String) {
        note = text
        noteTask?.cancel()
        guard !text.isEmpty else { return }
        noteTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(TalkController.noteSeconds * 1_000_000_000))
            guard !Task.isCancelled else { return }
            self?.note = ""
        }
    }

    /// The end of a long caption: "…the last words".
    nonisolated static func tail(_ text: String) -> String {
        guard text.count > captionChars else { return text }
        var end = String(text.suffix(captionChars - 1))
        if let space = end.firstIndex(where: { $0.isWhitespace }) {
            end = String(end[end.index(after: space)...])
        }
        return "…" + end
    }

    /// The title and the line under it.
    var title: String {
        switch phase {
        case .off: return ""
        case .starting: return TalkRules.Words.starting
        case .listening: return push ? TalkRules.Words.hold : TalkRules.Words.listening
        case .hearing: return TalkRules.Words.hearing
        case .writing: return TalkRules.Words.writing
        case .thinking: return TalkRules.Words.thinking
        case .speaking: return TalkRules.Words.speaking
        case .paused: return TalkRules.Words.paused
        }
    }

    var hint: String {
        if !note.isEmpty { return note }
        switch phase {
        case .listening: return push ? TalkRules.Words.holdHint : TalkRules.Words.listeningHint
        case .hearing, .writing: return caption
        case .thinking: return push ? TalkRules.Words.holdInterrupt : ""
        case .speaking: return push ? TalkRules.Words.holdInterrupt : (interruptOn ? TalkRules.Words.speakingHint : TalkRules.Words.tapHint)
        case .paused: return TalkRules.Words.pausedHint
        default: return ""
        }
    }

    /// What the circle does, for VoiceOver.
    var orbLabel: String {
        if push { return TalkRules.Words.hold }
        switch phase {
        case .hearing: return TalkRules.Words.sendNow
        case .thinking, .speaking: return TalkRules.Words.interrupt
        case .paused: return TalkRules.Words.unmute
        case .listening: return TalkRules.Words.listening
        default: return TalkRules.Words.talk
        }
    }

    // MARK: Audio

    private func startAudio(api: APIClient) throws {
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.playAndRecord, mode: .voiceChat, options: [.defaultToSpeaker, .allowBluetooth])
        try session.setActive(true, options: .notifyOthersOnDeactivation)

        let engine = AVAudioEngine()
        // Echo cancellation: what Architect says through this engine is taken out of what the
        // microphone hears. (Without it, the conversation still works; Architect is then harder to
        // talk over.)
        try? engine.inputNode.setVoiceProcessingEnabled(true)
        _ = engine.mainMixerNode
        let speaker = Speaker(api: api, engine: engine)
        speaker.onState = { [weak self] state in
            guard let self, self.active else { return }
            if state == .speaking && self.phase == .thinking {
                self.setPhase(.speaking)
            } else if state == .idle && self.phase == .speaking {
                if let r = self.reply, r.done {
                    self.afterReply(r)
                } else {
                    self.setPhase(.thinking) // (the reply goes on in writing: its voice stopped)
                }
            }
        }
        speaker.onLevel = { [weak self] value in
            guard let self, self.phase == .speaking else { return }
            self.level = value
        }
        speaker.onError = { [weak self] message, fatal in
            guard let self, self.active else { return }
            // The voice is missing, or can't say this language: the rest of the conversation is
            // answered in writing (tried again when the person speaks another language).
            if fatal {
                self.voiceless = self.language
            }
            self.showNote(message)
        }
        try installTap(on: engine)
        engine.prepare()
        do {
            try engine.start()
        } catch {
            engine.inputNode.removeTap(onBus: 0)
            throw error
        }
        self.engine = engine
        self.speaker = speaker
    }

    private func installTap(on engine: AVAudioEngine) throws {
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0,
              let target = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: DictationController.rate, channels: 1, interleaved: true),
              let converter = AVAudioConverter(from: format, to: target)
        else {
            throw APIError.server(status: 0, message: Self.micMissing)
        }
        let mic = TalkMic(converter: converter, target: target)
        input.installTap(onBus: 0, bufferSize: 2048, format: format) { [weak self] buffer, _ in
            guard let piece = mic.convert(buffer) else { return }
            let pcm = piece.0
            let loudness = Double(VoiceText.meter(rms: piece.1))
            Task { @MainActor [weak self] in
                self?.onAudio(pcm, loudness)
            }
        }
    }

    /// Phone calls, Siri, another app's audio, and the app going to the background end the
    /// conversation; a new microphone or speaker (headphones) is picked up.
    private func watch() {
        let center = NotificationCenter.default
        observers.append(center.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: .main) { [weak self] note in
            let began = (note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt).flatMap(AVAudioSession.InterruptionType.init(rawValue:)) == .began
            guard began else { return }
            Task { @MainActor in self?.end() }
        })
        observers.append(center.addObserver(forName: UIApplication.didEnterBackgroundNotification, object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor in self?.end() }
        })
        if let engine {
            observers.append(center.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in
                Task { @MainActor in self?.restartAudio() }
            })
        }
    }

    /// The microphone or speaker changed (headphones in or out): start the engine again with them.
    private func restartAudio() {
        guard active, let engine else { return }
        engine.inputNode.removeTap(onBus: 0)
        speaker?.stop()
        do {
            try installTap(on: engine)
            engine.prepare()
            try engine.start()
        } catch {
            let app = self.app
            end()
            app?.showToast(Self.describe(error), icon: "mic.slash", isError: true, seconds: 6)
        }
    }

    static let micMissing = "This iPhone's microphone isn't available right now."

    private static func microphoneAllowed() async -> Bool {
        switch AVAudioApplication.shared.recordPermission {
        case .granted: return true
        case .denied: return false
        default:
            return await AVAudioApplication.requestRecordPermission()
        }
    }

    private static func describe(_ error: Error) -> String {
        (error as? LocalizedError)?.errorDescription ?? micMissing
    }
}

/// One turn of a conversation: a dictation on the PC (like voice typing), fed by the
/// conversation's microphone instead of its own. Audio goes about once a second; the PC answers
/// with the text so far.
@MainActor
private final class TalkTurn {
    private let api: APIClient
    private var id = ""
    private var seq = 0
    private var audio = Data()
    /// A piece that could not be sent yet: sent again with the same number.
    private var pending: (seq: Int, data: Data)?
    private var opening: Task<Void, Never>?
    private var loop: Task<Void, Never>?
    private var closed = false
    private var samples = 0
    /// What was heard so far (fixed text and the guess for the last words).
    private(set) var text = ""
    /// The language the PC hears ("en", ...), once it knows.
    private(set) var language = ""

    var onText: ((String) -> Void)?
    /// The dictation stopped (it couldn't start, or the PC refused a piece).
    var onError: ((String) -> Void)?

    init(api: APIClient) {
        self.api = api
    }

    /// Seconds of audio in this turn.
    var seconds: Double { Double(samples) / DictationController.rate }

    func push(_ pcm: Data) {
        guard !closed, !pcm.isEmpty else { return }
        audio.append(pcm)
        samples += pcm.count / 2
    }

    func start() {
        opening = Task { [weak self] in
            guard let self else { return }
            do {
                let opened = try await self.api.send(DictationResult.self, "POST", "/api/dictation", body: EmptyBody())
                self.id = opened.id
                if self.closed {
                    self.forget()
                    return
                }
                self.loop = Task { [weak self] in
                    while !Task.isCancelled {
                        try? await Task.sleep(nanoseconds: DictationController.sendEvery)
                        guard let self, !Task.isCancelled, !self.closed else { return }
                        await self.sendPiece(final: false)
                    }
                }
            } catch {
                if !self.closed {
                    self.closed = true
                    self.onError?(Self.describe(error))
                }
            }
        }
    }

    /// Sends the rest and returns the whole text; `error` when the PC didn't take the end of it.
    func finish() async -> (text: String, error: String?) {
        await opening?.value
        guard !id.isEmpty else { return (text, nil) }
        closed = true
        loop?.cancel()
        loop = nil
        let error = await sendPiece(final: true)
        return (text, error)
    }

    /// Drops the turn (nothing of it is sent as a message).
    func cancel() {
        closed = true
        loop?.cancel()
        loop = nil
        forget()
    }

    private func forget() {
        guard !id.isEmpty else { return }
        let gone = id
        id = ""
        let api = self.api
        Task { try? await api.call("DELETE", "/api/dictation/\(gone)") }
    }

    /// Sends what came in since the last piece. Returns a sentence when it failed for good.
    @discardableResult
    private func sendPiece(final: Bool) async -> String? {
        guard !id.isEmpty else { return nil }
        // A piece that didn't arrive goes again exactly as it was: the PC ignores a number it
        // already has, so nothing is heard twice.
        if let waiting = pending {
            let failed = await post(waiting, final: false, attempts: final ? 3 : 1)
            if failed != nil {
                return final ? failed : nil
            }
        }
        let data = audio
        audio = Data()
        if data.isEmpty && !final { return nil }
        seq += 1
        let piece = (seq: seq, data: data)
        pending = piece
        return await post(piece, final: final, attempts: final ? 3 : 1)
    }

    /// Sends one piece. Returns nil when the PC took it, else what went wrong.
    private func post(_ piece: (seq: Int, data: Data), final: Bool, attempts: Int) async -> String? {
        let body = DictationAudioBody(seq: piece.seq, audio: piece.data.base64EncodedString(), final: final)
        var last = ""
        for attempt in 1...attempts {
            guard !id.isEmpty else { return nil }
            do {
                let result = try await api.send(DictationResult.self, "POST", "/api/dictation/\(id)/audio", body: body)
                pending = nil
                text = VoiceText.spoken(result.text, result.partial)
                if !result.language.isEmpty {
                    language = result.language
                }
                onText?(text)
                return nil
            } catch let error as APIError where error.statusCode == nil || error.statusCode == 503 || error.statusCode == 504 {
                // The connection dropped or the PC is busy: keep the piece and try again.
                last = Self.describe(error)
                if attempt < attempts {
                    try? await Task.sleep(nanoseconds: 700_000_000)
                }
            } catch {
                // The PC refused (the dictation ended, too long, a piece went missing).
                pending = nil
                let message = Self.describe(error)
                if !final && !closed {
                    closed = true
                    loop?.cancel()
                    loop = nil
                    onError?(message)
                }
                return message
            }
        }
        return last
    }

    private static func describe(_ error: Error) -> String {
        (error as? LocalizedError)?.errorDescription ?? TalkRules.Words.notHeard
    }
}

/// Turns the microphone's audio into 16 kHz mono 16-bit pieces and their loudness (runs on the
/// audio thread).
private final class TalkMic: @unchecked Sendable {
    private let converter: AVAudioConverter
    private let target: AVAudioFormat

    init(converter: AVAudioConverter, target: AVAudioFormat) {
        self.converter = converter
        self.target = target
    }

    func convert(_ buffer: AVAudioPCMBuffer) -> (Data, Float)? {
        let ratio = target.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio) + 32
        guard let out = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else { return nil }
        var given = false
        var error: NSError?
        let status = converter.convert(to: out, error: &error) { _, inputStatus in
            if given {
                inputStatus.pointee = .noDataNow
                return nil
            }
            given = true
            inputStatus.pointee = .haveData
            return buffer
        }
        guard status != .error, error == nil, let channel = out.int16ChannelData else { return nil }
        let count = Int(out.frameLength)
        guard count > 0 else { return nil }
        var sum: Float = 0
        for i in 0..<count {
            let x = Float(channel[0][i]) / 32768
            sum += x * x
        }
        return (Data(bytes: channel[0], count: count * 2), (sum / Float(count)).squareRoot())
    }
}
