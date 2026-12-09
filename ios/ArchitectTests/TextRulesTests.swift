import XCTest
@testable import Architect

/// The words and small rules of Thinking, the queue, Projects and the live link rule.
final class TextRulesTests: XCTestCase {
    // MARK: Thinking

    func testEffortLevels() {
        XCTAssertEqual(Effort.level(""), "auto")
        XCTAssertEqual(Effort.level("bogus"), "auto")
        XCTAssertEqual(Effort.level("high"), "high")
        XCTAssertEqual(Effort.label("medium"), "Medium")
        XCTAssertEqual(Effort.label(""), "Auto")
        XCTAssertTrue(Effort.isLevel("off"))
        XCTAssertFalse(Effort.isLevel(""))
    }

    func testEffortOffer() {
        let none = Effort.offer(thinking: false, effort: [])
        XCTAssertFalse(none.canThink)
        XCTAssertTrue(none.levels.isEmpty)
        let some = Effort.offer(thinking: true, effort: ["high", "low", "bogus"])
        XCTAssertEqual(some.levels, ["auto", "low", "high"])
        XCTAssertEqual(Effort.offer(thinking: true, effort: nil).levels, Effort.levels)
    }

    func testEffortShownUsesTheNextLevelUp() {
        let some = Effort.offer(thinking: true, effort: ["low", "high"])
        XCTAssertEqual(Effort.shown("medium", offer: some), "high")
        XCTAssertEqual(Effort.shown("off", offer: some), "low")
        XCTAssertEqual(Effort.shown("", offer: some), "auto")
        XCTAssertEqual(Effort.shown("low", offer: some), "low")
        let all = Effort.offer(thinking: nil, effort: nil)
        XCTAssertEqual(Effort.shown("medium", offer: all), "medium")
    }

    func testRetryLabel() {
        XCTAssertEqual(Effort.retryLabel("low"), "Retry with Low thinking")
        XCTAssertEqual(Effort.retryLabel("medium"), "Retry with Medium thinking")
        XCTAssertEqual(Effort.retryLabel("off"), "Retry without thinking")
    }

    // MARK: The queue

    func testQueueLabel() {
        XCTAssertEqual(QueueText.label(count: 1, generating: true), "1 message waiting · goes out when this reply finishes")
        XCTAssertEqual(QueueText.label(count: 3, generating: true), "3 messages waiting · they go out one by one when this reply finishes")
        XCTAssertEqual(QueueText.label(count: 2, generating: false), "2 messages waiting · not sent yet")
    }

    func testQueuePreview() {
        XCTAssertEqual(QueueText.preview(QueuedMessage(id: "q", content: "  Hello\n\n  there  ")), "Hello there")
        XCTAssertEqual(QueueText.preview(QueuedMessage(id: "q", content: "", images: ["a", "b"])), "2 images")
        XCTAssertEqual(QueueText.preview(QueuedMessage(id: "q", content: "", images: ["a"])), "Image")
        let long = QueueText.preview(QueuedMessage(id: "q", content: String(repeating: "x", count: 400)))
        XCTAssertEqual(long.count, 301)
        XCTAssertTrue(long.hasSuffix("…"))
    }

    func testMissedReplyAfterAReconnect() {
        var question = ChatMessage.localUser(text: "Hi", images: [])
        question.id = "u1"
        let waiting = ChatMessage.pendingAssistant(id: "a1", modelName: "Model")
        var next = ChatMessage()
        next.id = "a2"
        next.pending = true
        // The reply on screen comes back: it takes its own place.
        XCTAssertFalse(StreamRules.missedReply(waiting, in: [question, waiting]))
        // Another reply while that one still waits here: its end was missed, so load again.
        XCTAssertTrue(StreamRules.missedReply(next, in: [question, waiting]))
        // Nothing waits here: the new reply is simply added.
        var finished = waiting
        finished.pending = false
        XCTAssertFalse(StreamRules.missedReply(next, in: [question, finished]))
        // A user message, or a reply without an id, never counts.
        XCTAssertFalse(StreamRules.missedReply(question, in: [waiting]))
        XCTAssertFalse(StreamRules.missedReply(ChatMessage(), in: [question, waiting]))
    }

    // MARK: Projects

    func testSizesAndCounts() {
        XCTAssertEqual(ProjectText.size(512), "512 B")
        XCTAssertEqual(ProjectText.size(482_113), "471 KB")
        XCTAssertEqual(ProjectText.size(3_912_448), "3.7 MB")
        XCTAssertEqual(ProjectText.size(-1), "0 B")
        XCTAssertEqual(ProjectText.plural(1, "file"), "1 file")
        XCTAssertEqual(ProjectText.plural(2, "file"), "2 files")
        XCTAssertEqual(ProjectText.plural(0, "chat"), "0 chats")
        XCTAssertEqual(ProjectText.metaLine(files: 3, chats: 1, ago: ""), "3 files · 1 chat")
        XCTAssertEqual(ProjectText.metaLine(files: 0, chats: 2, ago: "3 days ago"), "0 files · 2 chats · 3 days ago")
        XCTAssertEqual(ProjectText.name("  "), "Project")
        XCTAssertEqual(ProjectText.name(" Garden "), "Garden")
        XCTAssertEqual(ProjectText.kindLabel("docx"), "Word")
        XCTAssertEqual(ProjectText.kindLabel("something"), "File")
    }

    func testFileLines() {
        XCTAssertEqual(ProjectText.fileLine(ProjectFile(id: "f", name: "a.pdf", kind: "pdf", sizeBytes: 2048)).text, "PDF · 2 KB")
        let reading = ProjectText.fileLine(ProjectFile(id: "f", name: "a.pdf", status: "processing"))
        XCTAssertEqual(reading.text, ProjectText.reading)
        XCTAssertFalse(reading.warn)
        let failed = ProjectText.fileLine(ProjectFile(id: "f", name: "a.pdf", status: "failed", note: ""))
        XCTAssertEqual(failed.text, "No text found in this file.")
        XCTAssertTrue(failed.warn)
    }

    func testCapacity() {
        let ready = [ProjectFile(id: "f", name: "a.txt")]
        var knowledge = Knowledge()
        knowledge.mode = "search"
        knowledge.contextSize = 8192
        knowledge.tokens = 50_000
        let search = ProjectText.capacity(knowledge, files: ready)
        XCTAssertEqual(search?.text, ProjectText.tooMuchSearch)
        XCTAssertEqual(search?.warn, true)
        XCTAssertEqual(search?.fill, 1)
        knowledge.mode = "auto"
        XCTAssertEqual(ProjectText.capacity(knowledge, files: ready)?.text, ProjectText.tooMuchAuto)
        // Nothing the model can read yet: no line.
        XCTAssertNil(ProjectText.capacity(knowledge, files: [ProjectFile(id: "f", name: "a.pdf", status: "processing")]))
        XCTAssertNil(ProjectText.capacity(nil, files: ready))
    }

    func testInstructions() {
        XCTAssertEqual(ProjectText.estimatedTokens(""), 0)
        XCTAssertEqual(ProjectText.estimatedTokens("abc"), 1)
        XCTAssertEqual(ProjectText.estimatedTokens("abcd"), 2)
        XCTAssertEqual(ProjectText.estimatedTokens("\u{00E9}"), 1)
        XCTAssertEqual(ProjectText.instructionsWarning("Answer briefly.", contextSize: 8192), "")
        XCTAssertEqual(ProjectText.instructionsWarning(String(repeating: "a", count: 3000), contextSize: nil), "")
        let warning = ProjectText.instructionsWarning(String(repeating: "a", count: 3000), contextSize: 8192)
        XCTAssertTrue(warning.hasPrefix("These instructions use "))
        XCTAssertTrue(warning.hasSuffix(" tokens."))
        XCTAssertEqual(ProjectText.instructionsPreview("\n a \n\n b \n c\n d\n e"), "a\nb\nc\nd")
        let long = ProjectText.instructionsPreview(String(repeating: "x", count: 300))
        XCTAssertEqual(long.count, 280)
        XCTAssertTrue(long.hasSuffix("…"))
    }

    @MainActor
    func testUploadRowWords() {
        var upload = ProjectsModel.Upload(projectId: "p", name: "a.pdf", fileURL: nil, size: 10, phase: .waiting)
        XCTAssertEqual(upload.statusText, ProjectText.waiting)
        upload.phase = .uploading
        upload.progress = 0.4
        XCTAssertEqual(upload.statusText, "Uploading… 40 %")
        upload.phase = .interrupted
        XCTAssertEqual(upload.statusText, ProjectText.interrupted)
        // Refused for now only (423, screen control running): the PC's sentence, with Try again.
        upload.error = "Architect is controlling the PC right now."
        XCTAssertEqual(upload.statusText, "Architect is controlling the PC right now.")
        upload.phase = .refused
        upload.error = ProjectText.tooLarge
        XCTAssertEqual(upload.statusText, ProjectText.tooLarge)
    }

    // MARK: The live link rule

    func testCanonicalAddress() {
        XCTAssertEqual(LinkRule.canonical("HTTPS://Example.ORG/Blog/Router#part"), "https://example.org/Blog/Router")
        XCTAssertEqual(LinkRule.canonical("https://example.org"), "https://example.org/")
        XCTAssertEqual(LinkRule.canonical("https://example.org?q=1"), "https://example.org/?q=1")
        XCTAssertEqual(LinkRule.canonical("www.Example.org/a"), "https://www.example.org/a")
        XCTAssertEqual(LinkRule.canonical(" https://example.org/a \n"), "https://example.org/a")
        XCTAssertEqual(LinkRule.canonical("mailto:Alex@Example.com?subject=Hi"), "mailto:alex@example.com?subject=Hi")
        XCTAssertEqual(LinkRule.canonical("mailto:nobody"), "")
        XCTAssertEqual(LinkRule.canonical("javascript:alert(1)"), "")
        XCTAssertEqual(LinkRule.canonical("ftp://example.org/file"), "")
        XCTAssertEqual(LinkRule.canonical("https://exa mple.org"), "")
        XCTAssertEqual(LinkRule.canonical(""), "")
    }

    func testAllowedAddresses() {
        var reply = ChatMessage()
        reply.role = "assistant"
        reply.sources = [Source(n: 1, url: "https://Docs.Example.com/server")]
        let messages = [ChatMessage.localUser(text: "Read https://example.org/a please", images: []), reply]
        let allowed = LinkRule.allowed(messages: messages)
        XCTAssertTrue(allowed.contains("https://example.org/a"))
        XCTAssertTrue(allowed.contains("https://docs.example.com/server"))
        XCTAssertTrue(LinkRule.isAllowed(URL(string: "https://docs.example.com/server#top")!, in: allowed))
        XCTAssertFalse(LinkRule.isAllowed(URL(string: "https://tracker.example.net/collect?d=1")!, in: allowed))

        XCTAssertTrue(LinkRule.applies(projectId: "", messages: messages))
        XCTAssertTrue(LinkRule.applies(projectId: "p1", messages: []))
        XCTAssertFalse(LinkRule.applies(projectId: "", messages: [ChatMessage.localUser(text: "Hi", images: [])]))
    }

    func testRefusedLinkShowsItsAddress() {
        let refused = InlineMarkdown.render("[guide](https://evil.example.net/x)", allowed: [])
        XCTAssertEqual(String(refused.characters), "guide (https://evil.example.net/x)")
        XCTAssertTrue(refused.runs.allSatisfy { $0.link == nil })

        let styled = InlineMarkdown.render("[**bold** text](https://evil.example.net/x) and more", allowed: [])
        XCTAssertEqual(String(styled.characters), "bold text (https://evil.example.net/x) and more")
        XCTAssertTrue(styled.runs.allSatisfy { $0.link == nil })

        let kept = InlineMarkdown.render("[guide](https://example.org/blog/router)", allowed: ["https://example.org/blog/router"])
        XCTAssertEqual(String(kept.characters), "guide")
        XCTAssertTrue(kept.runs.contains { $0.link != nil })

        let finished = InlineMarkdown.render("[guide](https://evil.example.net/x)")
        XCTAssertEqual(String(finished.characters), "guide")
        XCTAssertTrue(finished.runs.contains { $0.link != nil })

        let script = InlineMarkdown.render("[x](javascript:alert(1))")
        XCTAssertTrue(script.runs.allSatisfy { $0.link == nil })
    }
}
