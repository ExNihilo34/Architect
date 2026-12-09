import XCTest
@testable import Architect

/// Voice conversations and "Read aloud" (Architect 2.2): the same rules as the web app
/// (tests/web/talkstate.test.mjs).
final class TalkRulesTests: XCTestCase {
    private func voice(_ state: String, enabled: Bool = true, mb: Int = 0, progress: Double = 0) -> VoiceStatus {
        var v = VoiceStatus()
        v.state = state
        v.enabled = enabled
        v.downloadMB = mb
        v.progress = progress
        return v
    }

    private func speech(_ state: String, enabled: Bool = true, mb: Int = 0, progress: Double = 0) -> SpeechStatus {
        var s = SpeechStatus()
        s.state = state
        s.enabled = enabled
        s.downloadMB = mb
        s.progress = progress
        return s
    }

    private let both = ["voice", "talk"]

    func testTalkNeedsVoiceTypingAndArchitectsVoice() {
        let ready = voice("ready")
        let said = speech("ready")
        XCTAssertEqual(TalkRules.talkAction(features: both, voice: ready, speech: said), "talk")
        XCTAssertEqual(TalkRules.talkAction(features: both, voice: ready, speech: speech("missing", mb: 334)), "setup")
        XCTAssertEqual(TalkRules.talkAction(features: both, voice: voice("failed"), speech: said), "setup")
        XCTAssertEqual(TalkRules.talkAction(features: both, voice: ready, speech: speech("installing")), "wait")
        XCTAssertEqual(TalkRules.talkAction(features: both, voice: voice("installing"), speech: speech("missing")), "wait")
        XCTAssertEqual(TalkRules.talkAction(features: both, voice: ready, speech: speech("ready", enabled: false)), "off")
        XCTAssertEqual(TalkRules.talkAction(features: both, voice: voice("ready", enabled: false), speech: said), "off")
        XCTAssertEqual(TalkRules.talkAction(features: both, voice: ready, speech: speech("unavailable")), "unavailable")
        XCTAssertEqual(TalkRules.talkAction(features: ["voice"], voice: ready, speech: said), "unavailable") // an older PC
        XCTAssertEqual(TalkRules.talkAction(features: both, voice: nil, speech: nil), "unavailable")
        XCTAssertTrue(TalkRules.talkShown(features: both, voice: ready, speech: speech("missing")))
        XCTAssertFalse(TalkRules.talkShown(features: both, voice: ready, speech: speech("ready", enabled: false)))
        XCTAssertFalse(TalkRules.talkShown(features: both, voice: voice("unavailable"), speech: said))
        XCTAssertFalse(TalkRules.talkShown(features: ["talk"], voice: nil, speech: nil))
    }

    func testWhatStillHasToBeDownloaded() {
        let parts = TalkRules.missingParts(voice: voice("missing", mb: 1227), speech: speech("missing", mb: 334))
        XCTAssertEqual(parts, [TalkRules.Part(what: "voice", mb: 1227), TalkRules.Part(what: "speech", mb: 334)])
        XCTAssertEqual(TalkRules.partsText(parts), "voice typing (about 1.2 GB) and Architect’s voice (about 334 MB)")
        XCTAssertEqual(TalkRules.partsText(TalkRules.missingParts(voice: voice("ready"), speech: speech("failed", mb: 334))), "Architect’s voice (about 334 MB)")
        XCTAssertEqual(TalkRules.missingParts(voice: voice("ready"), speech: speech("ready")), [])
        XCTAssertEqual(TalkRules.installProgress(voice: voice("installing", progress: 0.5), speech: speech("installing", progress: 1)), 0.75)
        XCTAssertEqual(TalkRules.installProgress(voice: voice("ready"), speech: speech("ready")), 0)
        XCTAssertTrue(TalkRules.Words.setupMessage("x").contains("stays on your PC"))
    }

    func testCodeIsNeverReadOut() {
        let closed = TalkRules.withoutCode("Run this:\n```js\nx()\n```\nDone.")
        XCTAssertEqual(closed.text, "Run this:\n\n\nDone.")
        XCTAssertFalse(closed.open)
        let open = TalkRules.withoutCode("Run this:\n```js\nx(")
        XCTAssertEqual(open.text, "Run this:\n")
        XCTAssertTrue(open.open)
        XCTAssertEqual(TalkRules.sentences("Run this:\n```js\nx();\n```\nThat is all.", done: true), ["Run this:", "That is all."])
        // An open block holds back what comes after it until it closes.
        XCTAssertEqual(TalkRules.sentences("First. Then:\n```\nlet a = 1. b", done: false), ["First.", "Then:"])
        XCTAssertEqual(TalkRules.sentences("First. Then:\n```\nlet a = 1. b", done: true), ["First.", "Then:"])
    }

    func testSentencesGrowWhileTheReplyIsWrittenAndNeverChange() {
        let reply = "Hello there! I’m Architect. Dr. Smith said 3.5 is fine, e.g. for tests. Is that right? Yes…  Done"
        let done = TalkRules.sentences(reply, done: true)
        XCTAssertEqual(done, ["Hello there!", "I’m Architect.", "Dr. Smith said 3.5 is fine, e.g. for tests.", "Is that right?", "Yes…", "Done"])
        var seen: [String] = []
        for n in 1...reply.count {
            let now = TalkRules.sentences(String(reply.prefix(n)), done: false)
            XCTAssertEqual(Array(now.prefix(seen.count)), seen, "prefix \(n)")
            seen = now
        }
        XCTAssertEqual(seen, Array(done.dropLast())) // the last bit waits for the end
        XCTAssertEqual(TalkRules.sentences("“Quoted.” Next one.", done: true), ["“Quoted.”", "Next one."])
    }

    func testLinesListsAndHeadingsEndSentences() {
        let md = "## Plan\n1. Buy milk\n2. Call Sam\n- one more\n|---|---|\nThat’s it"
        XCTAssertEqual(TalkRules.sentences(md, done: true), ["## Plan", "1. Buy milk", "2. Call Sam", "- one more", "That’s it"])
        XCTAssertEqual(TalkRules.sentences("Step 3. Then go.", done: true), ["Step 3.", "Then go."])
    }

    func testASentenceThatNeverEndsIsCut() {
        let long = String(repeating: "word, ", count: 80) + "end"
        let parts = TalkRules.sentences(long, done: true)
        XCTAssertGreaterThanOrEqual(parts.count, 2)
        XCTAssertTrue(parts.allSatisfy { $0.count <= 370 }, parts.map { "\($0.count)" }.joined(separator: ","))
        let squash: (String) -> String = { $0.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ") }
        XCTAssertEqual(squash(parts.joined(separator: " ")), squash(long))
    }

    func testTurnDetectorHearsATurnStartAndEnd() {
        var d = TurnDetector(silenceMs: 1000, minSpeechMs: 200)
        var t = 0.0
        func feed(_ level: Double, _ ms: Int) -> [TurnDetector.Event] {
            var out: [TurnDetector.Event] = []
            for _ in stride(from: 0, to: ms, by: 50) {
                t += 50
                let e = d.feed(level, at: t)
                if e != .none { out.append(e) }
            }
            return out
        }
        XCTAssertEqual(feed(0.1, 2000), []) // a quiet room
        XCTAssertEqual(feed(0.7, 100), []) // a click
        XCTAssertEqual(feed(0.1, 300), [])
        XCTAssertEqual(feed(0.7, 400), [.start])
        XCTAssertEqual(feed(0.1, 600), []) // a pause inside the turn
        XCTAssertEqual(feed(0.65, 500), [])
        XCTAssertEqual(feed(0.1, 1200), [.end])
        XCTAssertFalse(d.talking)
    }

    func testTurnDetectorLearnsANoisyRoomAndIsStrictWhileArchitectSpeaks() {
        var d = TurnDetector()
        var t = 0.0
        for _ in 0..<200 {
            t += 50
            _ = d.feed(0.3, at: t) // a fan
        }
        XCTAssertGreaterThan(d.threshold, 0.4)
        var events: [TurnDetector.Event] = []
        for _ in 0..<20 {
            t += 50
            let e = d.feed(0.36, at: t)
            if e != .none { events.append(e) }
        }
        XCTAssertEqual(events, []) // the fan doesn't start a turn
        var s = TurnDetector(strict: true)
        for _ in 0..<20 {
            t += 50
            let e = s.feed(0.5, at: t)
            if e != .none { events.append(e) }
        }
        XCTAssertEqual(events, []) // Architect's own voice in the microphone
        for _ in 0..<10 {
            t += 50
            let e = s.feed(0.8, at: t)
            if e != .none { events.append(e) }
        }
        XCTAssertEqual(events, [.start])
        // A turn that never pauses ends at maxMs.
        var m = TurnDetector(maxMs: 1000)
        events = []
        for _ in 0..<24 {
            t += 50
            let e = m.feed(0.8, at: t)
            if e != .none { events.append(e) }
        }
        XCTAssertEqual(events, [.start, .end])
    }

    func testOrbScale() {
        XCTAssertEqual(TalkRules.orbScale(0), 1)
        XCTAssertEqual(TalkRules.orbScale(2), TalkRules.orbScale(1))
        XCTAssertGreaterThan(TalkRules.orbScale(0.5), 1)
        XCTAssertLessThan(TalkRules.orbScale(0.5), TalkRules.orbScale(1))
    }

    func testReadAloudNeedsOnlyArchitectsVoice() {
        let missing = speech("missing", mb: 334)
        XCTAssertEqual(TalkRules.speechAction(features: both, speech: speech("ready")), "speak")
        XCTAssertEqual(TalkRules.speechAction(features: both, speech: missing), "setup")
        XCTAssertEqual(TalkRules.speechAction(features: both, speech: speech("failed")), "setup")
        XCTAssertEqual(TalkRules.speechAction(features: both, speech: speech("installing")), "wait")
        XCTAssertEqual(TalkRules.speechAction(features: both, speech: speech("ready", enabled: false)), "off")
        XCTAssertEqual(TalkRules.speechAction(features: both, speech: speech("unavailable")), "unavailable")
        XCTAssertEqual(TalkRules.speechAction(features: ["voice"], speech: speech("ready")), "unavailable") // an older PC
        XCTAssertEqual(TalkRules.speechAction(features: [], speech: nil), "unavailable")
        XCTAssertTrue(TalkRules.readAloudShown(features: both, speech: missing))
        XCTAssertFalse(TalkRules.readAloudShown(features: both, speech: speech("ready", enabled: false)))
        XCTAssertFalse(TalkRules.readAloudShown(features: both, speech: speech("unavailable")))
        XCTAssertFalse(TalkRules.readAloudShown(features: ["voice"], speech: speech("ready")))
    }

    func testARepliesLettersPickTheVoiceForItsLanguage() {
        XCTAssertEqual(TalkRules.scriptLanguage("Hello there, how are you?"), "")
        XCTAssertEqual(TalkRules.scriptLanguage("¿Dónde está la biblioteca?"), "") // Latin letters: the chosen voice
        XCTAssertEqual(TalkRules.scriptLanguage("你好，我是 Architect。今天想聊什么？"), "zh")
        XCTAssertEqual(TalkRules.scriptLanguage("こんにちは、元気ですか"), "") // Japanese: no voice yet
        XCTAssertEqual(TalkRules.scriptLanguage("Καλημέρα, τι κάνεις;"), "el")
        XCTAssertEqual(TalkRules.scriptLanguage("مرحبا كيف حالك"), "ar")
        XCTAssertEqual(TalkRules.scriptLanguage("नमस्ते, आप कैसे हैं?"), "hi")
        XCTAssertEqual(TalkRules.scriptLanguage("Привет, как дела?"), "ru")
        XCTAssertEqual(TalkRules.scriptLanguage("Привіт, як справи? Їжак і ґанок."), "uk")
        XCTAssertEqual(TalkRules.scriptLanguage("The word 你好 means hello in Chinese, and it is said often."), "")
        XCTAssertEqual(TalkRules.scriptLanguage(""), "")
        XCTAssertEqual(TalkRules.scriptLanguage("12345 !!!"), "")
    }

    func testStatusWithSpeechDecodes() throws {
        let json = #"{"features": ["voice", "talk", "messages"], "voice": {"enabled": true, "state": "ready"}, "speech": {"enabled": true, "state": "missing", "downloadMB": 334, "voices": ["af_heart"]}}"#
        let status = try JSONDecoder().decode(ArchitectStatus.self, from: Data(json.utf8))
        XCTAssertEqual(status.speech?.state, "missing")
        XCTAssertEqual(status.speech?.downloadMB, 334)
        XCTAssertEqual(TalkRules.talkAction(features: status.features, voice: status.voice, speech: status.speech), "setup")
        XCTAssertTrue(Features.has(Features.messages, in: status))
        let old = try JSONDecoder().decode(ArchitectStatus.self, from: Data(#"{"features": ["voice"]}"#.utf8))
        XCTAssertNil(old.speech)
        XCTAssertFalse(Features.has(Features.messages, in: old))
    }

    func testCaptionKeepsTheLastWords() {
        let short = "Hello there"
        XCTAssertEqual(TalkController.tail(short), short)
        let long = String(repeating: "word ", count: 60)
        let tail = TalkController.tail(long)
        XCTAssertTrue(tail.hasPrefix("…"))
        XCTAssertLessThanOrEqual(tail.count, TalkController.captionChars)
        XCTAssertFalse(tail.dropFirst().hasPrefix(" "))
    }
}
