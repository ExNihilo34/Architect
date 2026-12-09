import XCTest
@testable import Architect

/// The pure functions behind the work row and the Sources row (App/StepMerge.swift). The web app
/// has the same rules in architect/web/assets/ui/steps.js (tests/web/steps.test.mjs).
final class StepMergeTests: XCTestCase {
    private func step(_ id: String, kind: String = "search", status: String = "done", title: String = "",
                      at: Int? = nil) -> ToolStep {
        ToolStep(id: id, kind: kind, status: status, title: title, at: at)
    }

    private func source(_ n: Int, kind: String = "web", site: String = "", url: String = "", title: String = "",
                        read: Bool = false, cited: Bool = false) -> Source {
        Source(n: n, kind: kind, title: title, url: url, site: site, read: read, cited: cited)
    }

    // MARK: Merging stream events

    func testMergeAddsANewStepAtTheEnd() {
        let merged = StepMerge.merge(step("b"), into: [step("a")])
        XCTAssertEqual(merged.map(\.id), ["a", "b"])
    }

    func testMergeReplacesAStepInPlaceAndKeepsItsPlaceInTheThinking() {
        let running = step("a", status: "running", title: "Searching the web", at: 12)
        let done = step("a", status: "done", title: "Searched the web")
        let merged = StepMerge.merge(done, into: [running, step("b")])
        XCTAssertEqual(merged.map(\.id), ["a", "b"])
        XCTAssertEqual(merged[0].status, "done")
        XCTAssertEqual(merged[0].title, "Searched the web")
        XCTAssertEqual(merged[0].at, 12)

        let moved = StepMerge.merge(step("a", at: 20), into: [running])
        XCTAssertEqual(moved[0].at, 20)
    }

    func testMergeIgnoresAStepWithoutId() {
        XCTAssertEqual(StepMerge.merge(step(""), into: [step("a")]).map(\.id), ["a"])
    }

    func testMergeSourcesReplacesByNumberAndAddsTheRest() {
        let have = [source(1, site: "one.example"), source(2, site: "two.example")]
        let incoming = [source(2, site: "two-again.example", read: true), source(3, site: "three.example"), source(0, site: "zero")]
        let merged = StepMerge.merge(sources: incoming, into: have)
        XCTAssertEqual(merged.map(\.n), [1, 2, 3])
        XCTAssertEqual(merged[1].site, "two-again.example")
        XCTAssertTrue(merged[1].read)
    }

    func testOrderedKeepsOnePerNumber() {
        let list = [source(3), source(1, site: "first"), source(2), source(1, site: "last")]
        let ordered = StepMerge.ordered(list)
        XCTAssertEqual(ordered.map(\.n), [1, 2, 3])
        XCTAssertEqual(ordered[0].site, "last")
    }

    // MARK: The typewriter

    func testAStepWaitsForTheTextBeforeIt() {
        let steps = [step("a"), step("b")]
        let gates = ["b": StepGate(content: 10, reasoning: 4)]
        XCTAssertEqual(StepMerge.visibleSteps(steps, gates: gates, contentShown: 9, reasoningShown: 4).map(\.id), ["a"])
        XCTAssertEqual(StepMerge.visibleSteps(steps, gates: gates, contentShown: 10, reasoningShown: 3).map(\.id), ["a"])
        XCTAssertEqual(StepMerge.visibleSteps(steps, gates: gates, contentShown: 10, reasoningShown: 4).map(\.id), ["a", "b"])
        XCTAssertEqual(StepMerge.visibleSteps(steps, gates: [:], contentShown: 0, reasoningShown: 0).map(\.id), ["a", "b"])
        XCTAssertTrue(StepGate(content: 0, reasoning: 0).isOpen(content: 0, reasoning: 0))
    }

    // MARK: The timeline

    private func describe(_ items: [StepMerge.TimelineItem]) -> [String] {
        items.map { item in
            switch item.kind {
            case .thinking(let text):
                return "t:" + text
            case .step(let step):
                return "s:" + step.id
            }
        }
    }

    func testTimelineCutsTheThinkingWhereEachStepBegan() {
        let items = StepMerge.timeline(reasoning: "abc def", steps: [step("s1", at: 3), step("s2", at: 3), step("s3")])
        XCTAssertEqual(describe(items), ["t:abc", "s:s1", "s:s2", "s:s3", "t: def"])
        XCTAssertEqual(items.map(\.id), ["t0", "s0-s1", "s1-s2", "s2-s3", "t3"])
    }

    func testTimelineLeavesOutWhiteSpaceAndClampsPositions() {
        XCTAssertEqual(describe(StepMerge.timeline(reasoning: "abc   ", steps: [step("s1", at: 3)])), ["t:abc", "s:s1"])
        XCTAssertEqual(describe(StepMerge.timeline(reasoning: "ab", steps: [step("s1", at: 99)])), ["t:ab", "s:s1"])
        XCTAssertEqual(describe(StepMerge.timeline(reasoning: "ab", steps: [step("s1", at: -5)])), ["s:s1", "t:ab"])
        XCTAssertEqual(describe(StepMerge.timeline(reasoning: "", steps: [step("s1", at: 4)])), ["s:s1"])
        XCTAssertEqual(describe(StepMerge.timeline(reasoning: "only thinking", steps: [])), ["t:only thinking"])
    }

    func testTimelineCountsCharactersAsThePCDoes() {
        // Step.at counts Unicode scalars (Python's len): "café" is 4, a thumbs-up with a skin tone is 2.
        let accented = StepMerge.timeline(reasoning: "caf\u{00E9} ok", steps: [step("s1", at: 4)])
        XCTAssertEqual(describe(accented), ["t:caf\u{00E9}", "s:s1", "t: ok"])
        let emoji = StepMerge.timeline(reasoning: "a\u{1F44D}\u{1F3FD}b", steps: [step("s1", at: 3)])
        XCTAssertEqual(describe(emoji), ["t:a\u{1F44D}\u{1F3FD}", "s:s1", "t:b"])
    }

    func testTimelineOfTheSearchReply() throws {
        let chat = try Fixture.decode(Chat.self, "search_chat")
        let reply = chat.messages[1]
        let items = StepMerge.timeline(reasoning: reply.reasoning, steps: reply.steps)
        let kinds = describe(items).map { $0.hasPrefix("t:") ? "t" : String($0.dropFirst(2)) }
        XCTAssertEqual(kinds, ["t", "s1", "t", "s2", "t"])
        let thinking = items.compactMap { item -> String? in
            if case .thinking(let text) = item.kind { return text }
            return nil
        }
        XCTAssertEqual(thinking.joined(), reply.reasoning)
        XCTAssertTrue(thinking[0].hasSuffix("instead of guessing."))
        XCTAssertTrue(thinking[1].hasPrefix("\n\nThe first result"))
    }

    // MARK: Labels

    func testActiveLabel() {
        XCTAssertEqual(StepMerge.activeLabel(step("a", status: "running", title: "Searching the web")), "Searching the web…")
        XCTAssertEqual(StepMerge.activeLabel(step("a", status: "running", title: "Reading example.org…")), "Reading example.org…")
        XCTAssertEqual(StepMerge.activeLabel(step("a", status: "running")), "Using a tool…")
        XCTAssertEqual(StepMerge.activeLabel(step("a", kind: "screen", status: "waiting", title: "Click")), StepMerge.screenWaiting)
        XCTAssertEqual(StepMerge.activeLabel(step("a", kind: "files", status: "waiting")), "Waiting for your answer on the bar…")
    }

    func testSummaryText() {
        XCTAssertEqual(StepMerge.summaryText(steps: [], thinkingMs: 0), "")
        XCTAssertEqual(StepMerge.summaryText(steps: [], thinkingMs: 400), "Thought for 1 s")
        XCTAssertEqual(StepMerge.summaryText(steps: [], thinkingMs: 12_400), "Thought for 12 s")
        XCTAssertEqual(StepMerge.summaryText(steps: [step("a")], thinkingMs: 0), "Searched the web")
        XCTAssertEqual(StepMerge.summaryText(steps: [step("a"), step("b")], thinkingMs: 0), "Searched the web 2 times")
        XCTAssertEqual(StepMerge.summaryText(steps: [step("a", status: "error")], thinkingMs: 0), StepMerge.failedPhrase)
        XCTAssertEqual(StepMerge.summaryText(steps: [step("a", status: "error"), step("b")], thinkingMs: 0), "Searched the web")
        XCTAssertEqual(
            StepMerge.summaryText(steps: [step("a", kind: "page"), step("b", kind: "page"), step("c", kind: "files")], thinkingMs: 0),
            "Read 2 pages · Looked in the project files"
        )
        var click = step("c", kind: "screen")
        click.acted = true
        XCTAssertEqual(StepMerge.summaryText(steps: [click], thinkingMs: 0), "1 screen action")
        XCTAssertEqual(StepMerge.summaryText(steps: [click, click], thinkingMs: 0), "2 screen actions")
    }

    func testSummaryPartsMarkTheFailedSearch() {
        let parts = StepMerge.summaryParts("Thought for 7 s · Web search didn't work · Read a page")
        XCTAssertEqual(parts.map { $0.text }, ["Thought for 7 s", "Web search didn't work", "Read a page"])
        XCTAssertEqual(parts.map { $0.failed }, [false, true, false])
        XCTAssertTrue(StepMerge.summaryParts("").isEmpty)
    }

    func testWorkLabel() {
        let running = [step("a", status: "running", title: "Searching the web")]
        XCTAssertEqual(StepMerge.workLabel(stepsSummary: "", live: true, steps: running, writing: false, thinkingMs: 0),
                       StepMerge.WorkLabel(text: "Searching the web…", live: true))
        let done = [step("a", title: "Searched the web")]
        XCTAssertEqual(StepMerge.workLabel(stepsSummary: "", live: true, steps: done, writing: false, thinkingMs: 0),
                       StepMerge.WorkLabel(text: "Thinking…", live: true))
        // While the answer is written after the steps, the row says what was done.
        XCTAssertEqual(StepMerge.workLabel(stepsSummary: "", live: true, steps: done, writing: true, thinkingMs: 0),
                       StepMerge.WorkLabel(text: "Searched the web", live: false))
        // A finished reply shows the PC's words.
        XCTAssertEqual(StepMerge.workLabel(stepsSummary: "Thought for 3 s · Searched the web", live: false, steps: done,
                                           writing: true, thinkingMs: 0),
                       StepMerge.WorkLabel(text: "Thought for 3 s · Searched the web", live: false))
        // Nothing to summarize: the last step's title, else a plain fallback.
        XCTAssertEqual(StepMerge.workLabel(stepsSummary: "", live: false, steps: [step("x", kind: "teleport", title: "Beamed")],
                                           writing: true, thinkingMs: 0).text, "Beamed")
        XCTAssertEqual(StepMerge.workLabel(stepsSummary: "", live: false, steps: [step("x", kind: "teleport")],
                                           writing: true, thinkingMs: 0).text, "Used a tool")
    }

    func testRowSymbolAndStatus() {
        XCTAssertEqual(StepMerge.rowSymbol([step("a"), step("b", kind: "page", status: "running")]), "doc.text")
        XCTAssertEqual(StepMerge.rowSymbol([step("a", kind: "files")]), "folder")
        XCTAssertEqual(StepMerge.rowSymbol([]), "wrench.and.screwdriver")
        XCTAssertEqual(step("a", kind: "teleport").symbol, "wrench.and.screwdriver")
        XCTAssertEqual(step("a", status: "exploded").shownStatus, "done")
        XCTAssertTrue(step("a", status: "waiting").isActive)
        XCTAssertTrue(step("a", status: "refused").failed)
        XCTAssertFalse(step("a", status: "stopped").failed)
    }

    func testAnnouncement() {
        XCTAssertEqual(StepMerge.announcement(step("a", status: "running", title: "Searching the web")), "Searching the web")
        XCTAssertEqual(StepMerge.announcement(step("a", status: "stopped", title: "Searching the web")), "")
        let failed = ToolStep(id: "b", kind: "page", status: "error", title: "Read a page", error: "That site isn't answering.")
        XCTAssertEqual(StepMerge.announcement(failed), "Read a page. That site isn't answering.")
    }

    // MARK: Sources

    func testChipPlanShowsReadOrCitedSources() throws {
        let reply = try Fixture.decode(Chat.self, "search_chat").messages[1]
        let plan = StepMerge.chipPlan(reply.sources)
        XCTAssertEqual(plan.chips.map(\.n), [1, 2])
        XCTAssertEqual(plan.more, 3)
        XCTAssertEqual(StepMerge.moreLabel(plan.more), "+3 results")
        XCTAssertEqual(StepMerge.moreLabel(1), "+1 result")
    }

    func testChipPlanFallsBackToTheFirstThree() {
        let plan = StepMerge.chipPlan((1...5).map { source($0) })
        XCTAssertEqual(plan.chips.map(\.n), [1, 2, 3])
        XCTAssertEqual(plan.more, 2)
        let none = StepMerge.chipPlan([])
        XCTAssertTrue(none.chips.isEmpty)
        XCTAssertEqual(none.more, 0)
    }

    func testSourceName() {
        XCTAssertEqual(StepMerge.sourceName(source(1, site: "example.org", url: "https://other.example")), "example.org")
        XCTAssertEqual(StepMerge.sourceName(source(1, url: "https://www.Example.com/page")), "example.com")
        XCTAssertEqual(StepMerge.sourceName(source(1, title: "A title")), "A title")
        XCTAssertEqual(StepMerge.sourceName(source(1)), "Web page")
        XCTAssertEqual(StepMerge.sourceName(Source(n: 2, kind: "file", title: "Offer roof.pdf", place: "page 3")), "Offer roof.pdf, page 3")
        XCTAssertEqual(StepMerge.sourceName(Source(n: 2, kind: "file")), "File")
    }

    func testOnlyHttpAndHttpsAreOpened() {
        XCTAssertEqual(StepMerge.webURL(source(1, url: "https://example.org/a?b=1"))?.absoluteString, "https://example.org/a?b=1")
        XCTAssertNotNil(StepMerge.webURL(source(1, url: " http://example.org ")))
        XCTAssertNil(StepMerge.webURL(source(1, url: "javascript:alert(1)")))
        XCTAssertNil(StepMerge.webURL(source(1, url: "file:///etc/hosts")))
        XCTAssertNil(StepMerge.webURL(source(1, url: "https://")))
        XCTAssertNil(StepMerge.webURL(source(1, url: "")))
        XCTAssertNil(StepMerge.webURL(Source(n: 1, kind: "file", url: "https://example.org")))

        XCTAssertTrue(SafeLink.mayOpen(URL(string: "https://example.org")!))
        XCTAssertTrue(SafeLink.mayOpen(URL(string: "mailto:alex@example.com")!))
        XCTAssertFalse(SafeLink.mayOpen(URL(string: "tel:123")!))
        XCTAssertFalse(SafeLink.mayOpen(URL(string: "file:///etc/hosts")!))
        XCTAssertFalse(SafeLink.mayOpen(URL(string: "javascript:alert(1)")!))
    }
}
