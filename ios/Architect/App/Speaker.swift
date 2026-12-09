import AVFoundation
import Foundation

/// Architect's voice on the iPhone (Architect 2.2): says sentences one after another. Each sentence is
/// turned into speech on the PC (POST /api/speech, a WAV file), the next ones while the one before
/// is playing, so a long reply flows without gaps. Used by "Read aloud" on a reply and by voice
/// conversations (the same rules as the web app's ui/speaker.js).
///
/// It plays through an AVAudioEngine: its own, or the one of a voice conversation, whose
/// microphone then hears Architect's voice as an echo it can take out (voice processing).
@MainActor
final class Speaker {
    enum State: Equatable { case idle, speaking }

    /// .speaking when its voice starts to be heard, .idle when it has nothing more to say (also
    /// after stop(), and when nothing could be said).
    var onState: ((State) -> Void)?
    /// Loudness 0...1 about 30 times a second while it speaks (for the orb).
    var onLevel: ((Double) -> Void)?
    /// A sentence couldn't be said. `fatal`: the voice is missing or switched off, or has no voice
    /// for the language (409, 422): it stops. Otherwise the rest is still said.
    var onError: ((String, Bool) -> Void)?

    /// Sentences asked for before they are needed.
    static let ahead = 2

    private let api: APIClient
    private let engine: AVAudioEngine
    private let ownsEngine: Bool
    private let node = AVAudioPlayerNode()
    private var nodeFormat: AVAudioFormat?
    private var queue: [Sentence] = []
    /// No more sentences will come.
    private var ended = true
    /// A sentence is being fetched or played.
    private var active = false
    /// Its voice has been heard since it was last idle.
    private var heard = false
    private var generation = 0
    private var meterTimer: Timer?
    private var envelope: [Float] = []
    private var playStarted = 0.0

    private final class Sentence {
        let text: String
        let language: String
        var task: Task<Result<AVAudioPCMBuffer, Error>, Never>?

        init(text: String, language: String) {
            self.text = text
            self.language = language
        }
    }

    /// `engine`: a running engine to play through (a voice conversation's); nil: its own.
    init(api: APIClient, engine: AVAudioEngine? = nil) {
        self.api = api
        self.engine = engine ?? AVAudioEngine()
        self.ownsEngine = engine == nil
        self.engine.attach(node)
    }

    /// Something is being said, or is about to be.
    var speaking: Bool { active }

    /// Adds a sentence. `language`: a voice that speaks it ("" = the voice chosen on the PC).
    func say(_ text: String, language: String = "") {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        ended = false
        queue.append(Sentence(text: trimmed, language: language))
        fetchAhead()
        if !active {
            next(generation)
        }
    }

    /// No more sentences will come: idle once the last one has been said.
    func end() {
        ended = true
        if !active && queue.isEmpty {
            setIdle()
        }
    }

    /// Stops at once and forgets what was still to be said.
    func stop() {
        generation += 1
        for sentence in queue {
            sentence.task?.cancel()
        }
        queue = []
        ended = true
        if nodeFormat != nil {
            node.stop()
        }
        if active || heard {
            setIdle()
        }
    }

    /// Stops, and lets go of its own engine.
    func close() {
        stop()
        if ownsEngine && engine.isRunning {
            engine.stop()
        }
    }

    // MARK: Fetching

    private func fetchAhead() {
        for sentence in queue.prefix(Speaker.ahead + 1) where sentence.task == nil {
            let api = self.api
            let body = SpeechRequest(text: sentence.text, language: sentence.language.isEmpty ? nil : sentence.language)
            sentence.task = Task.detached(priority: .userInitiated) {
                do {
                    let data = try await api.bytes("POST", "/api/speech", body: body, accept: "audio/wav")
                    return .success(try Speaker.decode(data))
                } catch {
                    return .failure(error)
                }
            }
        }
    }

    /// A WAV file as audio the engine can play.
    nonisolated static func decode(_ data: Data) throws -> AVAudioPCMBuffer {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("architect-voice-\(UUID().uuidString).wav")
        try data.write(to: url, options: .atomic)
        defer { try? FileManager.default.removeItem(at: url) }
        let file = try AVAudioFile(forReading: url)
        guard file.length > 0,
              let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length))
        else {
            throw APIError.invalidResponse
        }
        try file.read(into: buffer)
        return buffer
    }

    // MARK: Playing

    private func next(_ gen: Int) {
        guard gen == generation else { return }
        guard !queue.isEmpty else {
            if ended {
                setIdle()
            } else {
                active = false // (waiting for the next sentence of a reply still being written)
            }
            return
        }
        active = true
        let sentence = queue[0]
        fetchAhead()
        Task { [weak self] in
            guard let result = await sentence.task?.value else { return }
            guard let self, gen == self.generation else { return }
            if !self.queue.isEmpty && self.queue[0] === sentence {
                self.queue.removeFirst()
            }
            switch result {
            case .success(let buffer):
                self.play(buffer, gen)
            case .failure(let error):
                if error is CancellationError { return }
                let status = (error as? APIError)?.statusCode
                let fatal = status == 409 || status == 422
                let message = (error as? LocalizedError)?.errorDescription ?? TalkRules.Words.speechFailed
                self.onError?(message, fatal)
                if fatal {
                    self.stop()
                } else {
                    self.next(gen)
                }
            }
        }
    }

    private func play(_ buffer: AVAudioPCMBuffer, _ gen: Int) {
        do {
            if nodeFormat != buffer.format {
                if nodeFormat != nil {
                    engine.disconnectNodeOutput(node)
                }
                engine.connect(node, to: engine.mainMixerNode, format: buffer.format)
                nodeFormat = buffer.format
            }
            if !engine.isRunning {
                engine.prepare()
                try engine.start()
            }
        } catch {
            onError?(TalkRules.Words.speechFailed, true)
            stop()
            return
        }
        envelope = Speaker.envelope(of: buffer)
        node.scheduleBuffer(buffer, completionCallbackType: .dataPlayedBack) { [weak self] _ in
            Task { @MainActor in
                guard let self, gen == self.generation else { return }
                self.next(gen)
            }
        }
        if !node.isPlaying {
            node.play()
        }
        playStarted = ProcessInfo.processInfo.systemUptime
        if !heard {
            heard = true
            onState?(.speaking)
        }
        startMeter()
    }

    private func setIdle() {
        active = false
        heard = false
        meterTimer?.invalidate()
        meterTimer = nil
        onLevel?(0)
        onState?(.idle)
    }

    // MARK: Loudness

    /// Loudness of every 1/30 s of the sentence, 0...1.
    nonisolated private static func envelope(of buffer: AVAudioPCMBuffer) -> [Float] {
        guard let channel = buffer.floatChannelData?[0] else { return [] }
        let frames = Int(buffer.frameLength)
        let step = max(1, Int(buffer.format.sampleRate / 30))
        var out: [Float] = []
        out.reserveCapacity(frames / step + 1)
        var start = 0
        while start < frames {
            let end = min(frames, start + step)
            var sum: Float = 0
            for i in start..<end {
                sum += channel[i] * channel[i]
            }
            let rms = (sum / Float(max(1, end - start))).squareRoot()
            out.append(VoiceText.meter(rms: rms))
            start = end
        }
        return out
    }

    private func startMeter() {
        guard meterTimer == nil else { return }
        meterTimer = Timer.scheduledTimer(withTimeInterval: 1.0 / 30, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.tickMeter() }
        }
    }

    private func tickMeter() {
        let index = Int((ProcessInfo.processInfo.systemUptime - playStarted) * 30)
        let level = index >= 0 && index < envelope.count ? Double(envelope[index]) : 0
        onLevel?(level)
    }
}
