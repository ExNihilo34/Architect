import Foundation

/// What a reply did with its tools, as pure functions (no UI, so ArchitectTests can check them).
/// The web app has the same in `architect/web/assets/ui/steps.js` (mergeStep, mergeSources, timeline,
/// chipPlan, summaryText, workLabel): keep the two in step.
enum StepMerge {
    /// The summary phrase that says every web search of a reply failed (drawn in the warning colour).
    static let failedPhrase = "Web search didn't work"
    /// A screen step waiting for the person at the PC.
    static let screenWaiting = "Waiting for your answer on the bar at the bottom of the screen."

    // MARK: Merging stream events

    /// A `step` event's step put into a list: it replaces the step with the same id (keeping the
    /// old place in the thinking when the new one has none), or is added at the end.
    static func merge(_ step: ToolStep, into steps: [ToolStep]) -> [ToolStep] {
        guard !step.id.isEmpty else { return steps }
        var list = steps
        if let index = list.firstIndex(where: { $0.id == step.id }) {
            var updated = step
            if updated.at == nil {
                updated.at = list[index].at
            }
            list[index] = updated
        } else {
            list.append(step)
        }
        return list
    }

    /// A `step` event's sources put into a reply's: one whose number is there already replaces it,
    /// any other is added.
    static func merge(sources incoming: [Source], into have: [Source]) -> [Source] {
        var list = have
        for source in incoming where source.n >= 1 {
            if let index = list.firstIndex(where: { $0.n == source.n }) {
                list[index] = source
            } else {
                list.append(source)
            }
        }
        return list
    }

    /// The sources as they are shown: one per number (the last wins), by number.
    static func ordered(_ sources: [Source]) -> [Source] {
        var byNumber: [Int: Source] = [:]
        for source in sources where source.n >= 1 {
            byNumber[source.n] = source
        }
        return byNumber.keys.sorted().compactMap { byNumber[$0] }
    }

    // MARK: The typewriter

    /// The steps that are on screen while a reply is written out letter by letter: a step waits
    /// until the text and thinking that arrived before it are shown (its gate). A step without a
    /// gate (it was there when the reply was first seen) is shown at once.
    static func visibleSteps(_ steps: [ToolStep], gates: [String: StepGate], contentShown: Int, reasoningShown: Int) -> [ToolStep] {
        steps.filter { step in
            guard let gate = gates[step.id] else { return true }
            return gate.isOpen(content: contentShown, reasoning: reasoningShown)
        }
    }

    // MARK: The opened work row

    /// One entry of the opened work row: a passage of thinking, or a step.
    struct TimelineItem: Equatable, Identifiable {
        enum Kind: Equatable {
            case thinking(String)
            case step(ToolStep)
        }

        let id: String
        let kind: Kind
    }

    /// The thinking cut where each step began (`Step.at`, a count of Unicode scalars, as Python
    /// counts), with the steps in between: one timeline in the order things happened. Passages
    /// that are only white space are left out.
    static func timeline(reasoning: String, steps: [ToolStep]) -> [TimelineItem] {
        let scalars = Array(reasoning.unicodeScalars)
        var items: [TimelineItem] = []
        var from = 0

        func think(upTo end: Int) {
            let stop = max(from, min(scalars.count, end))
            if stop > from {
                var view = String.UnicodeScalarView()
                view.append(contentsOf: scalars[from..<stop])
                let text = String(view)
                if text.contains(where: { !$0.isWhitespace }) {
                    items.append(TimelineItem(id: "t\(from)", kind: .thinking(text)))
                }
            }
            from = max(from, stop)
        }

        for (index, step) in steps.enumerated() {
            let at = step.at.map { max(from, min(scalars.count, $0)) } ?? from
            think(upTo: at)
            items.append(TimelineItem(id: "s\(index)-\(step.id)", kind: .step(step)))
        }
        think(upTo: scalars.count)
        return items
    }

    // MARK: Labels

    /// The line of a step while it runs: "Searching the web…", "Reading example.org…".
    static func activeLabel(_ step: ToolStep) -> String {
        if step.status == "waiting" {
            return step.kind == "screen" ? screenWaiting : "Waiting for your answer on the bar…"
        }
        let title = step.title.trimmingCharacters(in: .whitespacesAndNewlines)
        let text = title.isEmpty ? "Using a tool" : title
        return text.hasSuffix("…") || text.hasSuffix(".") ? text : text + "…"
    }

    /// The collapsed summary of a reply that has no `stepsSummary` from the PC (yet), worded as
    /// the PC words it: "Thought for 12 s · Searched the web · Read 2 pages".
    static func summaryText(steps: [ToolStep], thinkingMs: Int) -> String {
        var parts: [String] = []
        if thinkingMs > 0 {
            parts.append("Thought for \(max(1, Int((Double(thinkingMs) / 1000).rounded()))) s")
        }
        func finished(_ kind: String) -> Int {
            steps.filter { $0.kind == kind && $0.shownStatus == "done" }.count
        }
        let found = finished("search")
        if found > 0 {
            parts.append(found == 1 ? "Searched the web" : "Searched the web \(found) times")
        } else if steps.contains(where: { $0.kind == "search" && $0.shownStatus == "error" }) {
            parts.append(failedPhrase)
        }
        let pages = finished("page")
        if pages > 0 {
            parts.append(pages == 1 ? "Read a page" : "Read \(pages) pages")
        }
        if finished("files") > 0 {
            parts.append("Looked in the project files")
        }
        let actions = steps.filter { $0.kind == "screen" && $0.acted }.count
        if actions > 0 {
            parts.append(actions == 1 ? "1 screen action" : "\(actions) screen actions")
        }
        return parts.joined(separator: " · ")
    }

    /// A summary cut into its phrases; the one that says web search failed is marked.
    static func summaryParts(_ summary: String) -> [(text: String, failed: Bool)] {
        summary.components(separatedBy: " · ")
            .filter { !$0.isEmpty }
            .map { (text: $0, failed: $0 == failedPhrase) }
    }

    /// What the work row says. A live label shimmers; a finished reply shows the PC's summary.
    struct WorkLabel: Equatable {
        let text: String
        let live: Bool
    }

    /// `live`: the reply is still being written (or written out). `steps`: the steps on screen.
    /// `writing`: answer text has come after the last of them.
    static func workLabel(stepsSummary: String, live: Bool, steps: [ToolStep], writing: Bool, thinkingMs: Int) -> WorkLabel {
        let last = steps.last
        if live, let last, last.isActive {
            return WorkLabel(text: activeLabel(last), live: true)
        }
        if live && !writing {
            return WorkLabel(text: "Thinking…", live: true)
        }
        let own = live ? "" : stepsSummary.trimmingCharacters(in: .whitespacesAndNewlines)
        let summary = own.isEmpty ? summaryText(steps: steps, thinkingMs: thinkingMs) : own
        if !summary.isEmpty {
            return WorkLabel(text: summary, live: false)
        }
        let title = last?.title.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return WorkLabel(text: title.isEmpty ? "Used a tool" : title, live: false)
    }

    /// The SF Symbol of the work row: the step happening now, else the first one.
    static func rowSymbol(_ steps: [ToolStep]) -> String {
        (steps.first(where: { $0.isActive }) ?? steps.first)?.symbol ?? "wrench.and.screwdriver"
    }

    /// What VoiceOver says when a step starts or changes ("" for nothing).
    static func announcement(_ step: ToolStep) -> String {
        if step.status == "stopped" { return "" }
        let title = step.title.trimmingCharacters(in: .whitespacesAndNewlines)
        if step.failed {
            return [title, step.error.trimmingCharacters(in: .whitespacesAndNewlines)].filter { !$0.isEmpty }.joined(separator: ". ")
        }
        return title
    }

    // MARK: Sources

    /// Which chips the Sources row shows: the sources the model read or the answer cites, else
    /// the first three. The rest are behind "+n results".
    static func chipPlan(_ sources: [Source]) -> (chips: [Source], more: Int) {
        let all = ordered(sources)
        var chips = all.filter { $0.read || $0.cited }
        if chips.isEmpty {
            chips = Array(all.prefix(3))
        }
        return (chips, all.count - chips.count)
    }

    static func moreLabel(_ count: Int) -> String {
        count == 1 ? "+1 result" : "+\(count) results"
    }

    /// What a chip says after its number: the site, or the file name and the place in it.
    static func sourceName(_ source: Source) -> String {
        if source.kind == "file" {
            let title = source.title.trimmingCharacters(in: .whitespacesAndNewlines)
            let name = title.isEmpty ? "File" : title
            let place = source.place.trimmingCharacters(in: .whitespacesAndNewlines)
            return place.isEmpty ? name : "\(name), \(place)"
        }
        let site = source.site.trimmingCharacters(in: .whitespacesAndNewlines)
        if !site.isEmpty { return site }
        let host = hostOf(source.url)
        if !host.isEmpty { return host }
        let title = source.title.trimmingCharacters(in: .whitespacesAndNewlines)
        return title.isEmpty ? "Web page" : title
    }

    /// The address a web source opens, or nil: only http and https are ever opened.
    static func webURL(_ source: Source) -> URL? {
        guard source.kind == "web" else { return nil }
        return SafeLink.web(source.url)
    }

    /// The host of an address without "www.", or "".
    static func hostOf(_ raw: String) -> String {
        guard let host = URL(string: raw.trimmingCharacters(in: .whitespacesAndNewlines))?.host, !host.isEmpty else { return "" }
        let lower = host.lowercased()
        return lower.hasPrefix("www.") ? String(lower.dropFirst(4)) : lower
    }
}

/// The only addresses the app ever opens from text it was sent.
enum SafeLink {
    /// An http or https address with a host, or nil.
    static func web(_ raw: String) -> URL? {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let url = URL(string: text), let scheme = url.scheme?.lowercased(),
              scheme == "http" || scheme == "https", let host = url.host, !host.isEmpty else { return nil }
        return url
    }

    /// May this address be opened from a reply? http and https; mailto opens the Mail app.
    static func mayOpen(_ url: URL) -> Bool {
        let scheme = url.scheme?.lowercased() ?? ""
        if scheme == "mailto" { return true }
        return web(url.absoluteString) != nil
    }
}
