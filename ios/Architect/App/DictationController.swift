import AVFoundation
import Foundation
import Observation

/// Voice typing on the iPhone (Architect 2.2). The microphone is recorded as 16 kHz mono 16-bit
/// audio and sent to the PC about once a second; the PC's whisper.cpp answers with the text so
/// far, which the composer shows live. Finishing sends the last piece and keeps the text;
/// cancelling drops it. The words are turned into text on the PC only, never in the cloud.
@MainActor
@Observable
final class DictationController {
    enum Phase: Equatable { case idle, starting, listening, finishing }

    private(set) var phase: Phase = .idle
    /// Fixed text plus the guess for what is being said now.
    private(set) var spoken = ""
    /// Seconds recorded so far.
    private(set) var seconds = 0.0
    /// The last 32 loudness values (0...1), for the moving bars.
    private(set) var levels: [Float] = Array(repeating: 0, count: 32)
    /// The PC is still loading the voice model (the first piece takes a moment).
    private(set) var waitingForPC = false

    var isActive: Bool { phase != .idle }

    @ObservationIgnored private var api: APIClient?
    @ObservationIgnored private var id = ""
    @ObservationIgnored private var seq = 0
    @ObservationIgnored private var engine: AVAudioEngine?
    @ObservationIgnored private let samples = SampleBuffer()
    @ObservationIgnored private var loop: Task<Void, Never>?
    @ObservationIgnored private var meterTimer: Timer?
    @ObservationIgnored private var onError: ((String) -> Void)?
    /// A piece that could not be sent yet: sent again with the same number.
    @ObservationIgnored private var pending: (seq: Int, data: Data)?

    static let sendEvery: UInt64 = 900_000_000
    static let rate = 16_000.0

    /// Starts listening. `onError` gets a sentence for the user when something goes wrong; the
    /// text heard so far stays in `spoken`.
    func start(api: APIClient?, onError: @escaping (String) -> Void) async {
        guard phase == .idle, let api else { return }
        self.api = api
        self.onError = onError
        phase = .starting
        spoken = ""
        seconds = 0
        seq = 0
        pending = nil
        levels = Array(repeating: 0, count: levels.count)
        samples.reset()

        guard await Self.microphoneAllowed() else {
            phase = .idle
            onError(VoiceText.denied)
            return
        }
        do {
            let opened = try await api.send(DictationResult.self, "POST", "/api/dictation", body: EmptyBody())
            id = opened.id
            try startEngine()
        } catch {
            stopEngine()
            if !id.isEmpty {
                let gone = id
                Task { try? await api.call("DELETE", "/api/dictation/\(gone)") }
            }
            id = ""
            phase = .idle
            onError(Self.describe(error))
            return
        }
        phase = .listening
        waitingForPC = true
        meterTimer = Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.tickMeter() }
        }
        loop = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: Self.sendEvery)
                guard let self, !Task.isCancelled, self.phase == .listening else { return }
                await self.sendPiece(final: false)
            }
        }
    }

    /// Stops listening, sends the rest and returns the whole text ("" when nothing was heard).
    func finish() async -> String {
        guard phase == .listening || phase == .starting else { return spoken }
        phase = .finishing
        loop?.cancel()
        loop = nil
        stopEngine()
        await sendPiece(final: true)
        let text = spoken
        reset()
        return text
    }

    /// Stops listening and drops what was said.
    func cancel() {
        guard phase != .idle else { return }
        loop?.cancel()
        loop = nil
        stopEngine()
        if let api, !id.isEmpty {
            let gone = id
            Task { try? await api.call("DELETE", "/api/dictation/\(gone)") }
        }
        spoken = ""
        reset()
    }

    private func reset() {
        meterTimer?.invalidate()
        meterTimer = nil
        id = ""
        pending = nil
        waitingForPC = false
        phase = .idle
        levels = Array(repeating: 0, count: levels.count)
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    // MARK: Sending

    private func sendPiece(final: Bool) async {
        guard !id.isEmpty else { return }
        // A piece that didn't arrive goes again exactly as it was: the PC ignores a number it
        // already has, so nothing is heard twice.
        if let waiting = pending {
            guard await post(waiting, final: false, attempts: final ? 3 : 1) else { return }
        }
        let data = samples.take()
        if data.isEmpty && !final { return }
        seq += 1
        let piece = (seq: seq, data: data)
        pending = piece
        _ = await post(piece, final: final, attempts: final ? 3 : 1)
    }

    /// Sends one piece. False when it should be sent again later or the dictation stopped.
    private func post(_ piece: (seq: Int, data: Data), final: Bool, attempts: Int) async -> Bool {
        guard let api, !id.isEmpty else { return false }
        let body = DictationAudioBody(seq: piece.seq, audio: piece.data.base64EncodedString(), final: final)
        for attempt in 1...attempts {
            do {
                let result = try await api.send(DictationResult.self, "POST", "/api/dictation/\(id)/audio", body: body)
                pending = nil
                waitingForPC = false
                if phase != .idle {
                    spoken = VoiceText.spoken(result.text, result.partial)
                    seconds = max(seconds, result.seconds)
                }
                return true
            } catch let error as APIError where error.statusCode == nil || error.statusCode == 503 || error.statusCode == 504 {
                // The connection dropped or the PC is busy: keep the piece and try again.
                if attempt < attempts {
                    try? await Task.sleep(nanoseconds: 700_000_000)
                } else if final {
                    onError?(Self.describe(error))
                }
            } catch {
                // The PC refused (the dictation ended, too long, a piece went missing): keep the
                // text so far and stop listening.
                pending = nil
                onError?(Self.describe(error))
                if phase == .listening {
                    loop?.cancel()
                    loop = nil
                    stopEngine()
                    let text = spoken
                    reset()
                    finishedEarly?(text)
                }
                return false
            }
        }
        return false
    }

    /// Called when the PC ended the dictation by itself; the composer keeps the text.
    @ObservationIgnored var finishedEarly: ((String) -> Void)?

    // MARK: Recording

    private static func microphoneAllowed() async -> Bool {
        switch AVAudioApplication.shared.recordPermission {
        case .granted: return true
        case .denied: return false
        default:
            return await AVAudioApplication.requestRecordPermission()
        }
    }

    private func startEngine() throws {
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.record, mode: .default)
        try session.setActive(true, options: .notifyOthersOnDeactivation)

        let engine = AVAudioEngine()
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0,
              let target = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Self.rate, channels: 1, interleaved: true),
              let converter = AVAudioConverter(from: format, to: target)
        else {
            throw APIError.server(status: 0, message: "This iPhone's microphone isn't available right now.")
        }
        let sink = samples
        input.installTap(onBus: 0, bufferSize: 4096, format: format) { buffer, _ in
            sink.convert(buffer, with: converter, to: target)
        }
        engine.prepare()
        try engine.start()
        self.engine = engine
    }

    private func stopEngine() {
        if let engine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
        }
        engine = nil
    }

    private func tickMeter() {
        guard phase == .listening else { return }
        let (rms, recorded) = samples.meter()
        levels.removeFirst()
        levels.append(VoiceText.meter(rms: rms))
        seconds = max(seconds, recorded)
    }

    private static func describe(_ error: Error) -> String {
        (error as? LocalizedError)?.errorDescription ?? "Voice typing stopped. Please try again."
    }
}

/// Audio waiting to be sent, filled from the audio thread.
private final class SampleBuffer: @unchecked Sendable {
    private let lock = NSLock()
    private var data = Data()
    private var lastRMS: Float = 0
    private var total = 0

    func reset() {
        lock.lock(); defer { lock.unlock() }
        data = Data()
        lastRMS = 0
        total = 0
    }

    func take() -> Data {
        lock.lock(); defer { lock.unlock() }
        let out = data
        data = Data()
        return out
    }

    /// Loudness of the latest buffer and the seconds recorded so far.
    func meter() -> (Float, Double) {
        lock.lock(); defer { lock.unlock() }
        return (lastRMS, Double(total) / DictationController.rate)
    }

    func convert(_ buffer: AVAudioPCMBuffer, with converter: AVAudioConverter, to target: AVAudioFormat) {
        let ratio = target.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio) + 32
        guard let out = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else { return }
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
        guard status != .error, error == nil, let channel = out.int16ChannelData else { return }
        let count = Int(out.frameLength)
        guard count > 0 else { return }
        var sum: Float = 0
        for i in 0..<count {
            let x = Float(channel[0][i]) / 32768
            sum += x * x
        }
        let bytes = Data(bytes: channel[0], count: count * 2)
        lock.lock()
        data.append(bytes)
        total += count
        lastRMS = (sum / Float(count)).squareRoot()
        lock.unlock()
    }
}
