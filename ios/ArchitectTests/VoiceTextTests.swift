import XCTest
@testable import Architect

/// Voice typing (Architect 2.2): the status it reads and the small rules of the microphone.
final class VoiceTextTests: XCTestCase {
    private func status(_ json: String) throws -> ArchitectStatus {
        try JSONDecoder().decode(ArchitectStatus.self, from: Data(json.utf8))
    }

    func testStatusWithoutVoiceStillDecodes() throws {
        let s = try status(#"{"features": ["tools"]}"#)
        XCTAssertNil(s.voice)
        XCTAssertEqual(VoiceText.action(features: s.features, voice: s.voice), "unavailable")
        XCTAssertFalse(VoiceText.shown(features: s.features, voice: s.voice))
    }

    func testStatusWithVoice() throws {
        let s = try status(#"{"features": ["voice"], "voice": {"enabled": true, "state": "installing", "progress": 0.42, "downloadMB": 1227, "quality": "best"}}"#)
        XCTAssertEqual(s.voice?.state, "installing")
        XCTAssertEqual(s.voice?.downloadMB, 1227)
        XCTAssertEqual(VoiceText.action(features: s.features, voice: s.voice), "wait")
        XCTAssertTrue(VoiceText.shown(features: s.features, voice: s.voice))
    }

    func testActions() {
        var v = VoiceStatus()
        v.state = "ready"
        XCTAssertEqual(VoiceText.action(features: ["voice"], voice: v), "record")
        v.state = "missing"
        XCTAssertEqual(VoiceText.action(features: ["voice"], voice: v), "setup")
        v.state = "failed"
        XCTAssertEqual(VoiceText.action(features: ["voice"], voice: v), "setup")
        v.state = "unavailable"
        XCTAssertEqual(VoiceText.action(features: ["voice"], voice: v), "unavailable")
        v.state = "ready"
        v.enabled = false
        XCTAssertEqual(VoiceText.action(features: ["voice"], voice: v), "off")
        XCTAssertFalse(VoiceText.shown(features: ["voice"], voice: v))
        v.enabled = true
        XCTAssertEqual(VoiceText.action(features: [], voice: v), "unavailable")
    }

    func testSpokenAndCompose() {
        XCTAssertEqual(VoiceText.spoken("Hello there.", " how are"), "Hello there. how are")
        XCTAssertEqual(VoiceText.spoken("", "how"), "how")
        XCTAssertEqual(VoiceText.spoken(" Done. ", ""), "Done.")
        XCTAssertEqual(VoiceText.compose(before: "", spoken: "Hi"), "Hi")
        XCTAssertEqual(VoiceText.compose(before: "Note:", spoken: "Hi"), "Note: Hi")
        XCTAssertEqual(VoiceText.compose(before: "Note: ", spoken: "Hi"), "Note: Hi")
        XCTAssertEqual(VoiceText.compose(before: "Note:", spoken: ""), "Note:")
    }

    func testWordsAndNumbers() {
        XCTAssertEqual(VoiceText.clock(0), "0:00")
        XCTAssertEqual(VoiceText.clock(75.9), "1:15")
        XCTAssertEqual(VoiceText.megabytes(574), "574 MB")
        XCTAssertEqual(VoiceText.megabytes(1227), "1.2 GB")
        XCTAssertEqual(VoiceText.installing(0.424), "Getting voice typing ready… 42%")
        XCTAssertTrue(VoiceText.setupMessage(1227).contains("about 1.2 GB"))
        XCTAssertEqual(VoiceText.meter(rms: 0), 0)
        XCTAssertEqual(VoiceText.meter(rms: 1), 1)
        XCTAssertGreaterThan(VoiceText.meter(rms: 0.1), VoiceText.meter(rms: 0.01))
    }
}
