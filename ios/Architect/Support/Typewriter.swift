import Foundation

/// The letter-by-letter reveal of a reply while it is being written: how fast, and where the text
/// may be cut. The web app has the same in `architect/web/assets/ui/typewriter.js` (same constants,
/// same formula; its tests are in `tests/web/typewriter.test.mjs`).
///
/// Pacing. Let b be the backlog (letters received but not on screen yet), a the model's own speed
/// (letters per second, smoothed) and T = `catchUpMs`. Letters are shown at the rate
///
///     r = max(floorRate, a, b / T)
///
/// * b / T alone makes the backlog fall like e^(-t/T): what arrives is on screen about T later,
///   and a fast model is followed T = 0.2 s of its writing behind, however fast it is. Taken
///   exactly over a frame of dt, this term shows b * (1 - e^(-dt/T)) letters, so the curve is the
///   same at any frame rate and a late frame never shows more than there is.
/// * a keeps the pace even for a slow model: each token's letters are spread over the time until
///   the next token instead of popping in and waiting. a is a low-pass filter of what arrives,
///   a <- a * e^(-dt/W) + arrived / W with W = `rateWindowMs`.
/// * `floorRate` finishes what is left at a typing pace when the model pauses.
/// * When the reply has ended, the rest has to be on screen `finishMs` later: the rate is at
///   least b / (time left).
/// The fraction of a letter that is left over is carried to the next frame.
enum Typewriter {
    /// Letters per second.
    static let floorRate = 30.0
    static let catchUpMs = 200.0
    static let rateWindowMs = 600.0
    static let finishMs = 250.0
    /// More than this many letters behind (a reply that arrived in one piece): shown at once.
    static let snapCharacters = 2000
    /// A frame this late (the app was in the background or busy): shown at once, not replayed.
    static let stallMs = 400.0
    /// A frame counts as at most this long, so one slow frame doesn't show a burst.
    static let maxFrameMs = 100.0

    /// How many letters to show in a frame (a fraction is fine: the caller carries it over).
    /// `backlog`: letters received but not shown; `dtMs`: time since the last frame; `rate`: the
    /// model's speed in letters per second; `finishMs`: when the reply has ended, the time left
    /// for the rest, counted from the last frame (infinity while it is still being written).
    static func paceStep(backlog: Double, dtMs: Double, rate: Double = 0, finishMs: Double = .infinity) -> Double {
        guard backlog > 0, dtMs > 0 else { return 0 }
        if finishMs <= dtMs { return backlog }
        let steady = max(floorRate, rate) * dtMs / 1000
        let catchUp = backlog * (1 - exp(-dtMs / catchUpMs))
        let finish = finishMs.isFinite ? backlog * dtMs / finishMs : 0
        return min(backlog, max(steady, max(catchUp, finish)))
    }

    /// The model's speed in letters per second: the old value, `dtMs` later, after `arrived`
    /// more letters.
    static func arrivalRate(_ rate: Double, arrived: Double, dtMs: Double) -> Double {
        rate * exp(-max(0, dtMs) / rateWindowMs) + arrived * 1000 / rateWindowMs
    }
}

/// Where a tool step came in while a reply was being written: how long the reply's text and
/// thinking were then, in UTF-8 bytes (as `Reveal` counts). Things appear in the order they
/// happened: the step line is not typed, it appears at once, but only when everything that arrived
/// before it is on screen. Sources, notices and the actions under a reply wait for the end of the
/// reveal (the reply counts as pending until then). The web app has the same (`gateAt`, `gateOpen`
/// in typewriter.js).
struct StepGate: Equatable {
    let content: Int
    let reasoning: Int

    /// Is everything that arrived before the step on screen?
    func isOpen(content shownContent: Int, reasoning shownReasoning: Int) -> Bool {
        shownContent >= content && shownReasoning >= reasoning
    }
}

/// How much of one text is on screen, and what the pacing needs to remember. The text may only
/// grow by having text added at its end; for any other change make a new `Reveal`.
///
/// The cut never falls inside a character (an emoji with its modifiers, a letter with its
/// accents), inside a run of markers ("**", "```"), inside a code fence line or a table row, or
/// inside the hidden part of a link ("](https://…)"). When such a unit isn't all there yet, the
/// reveal waits in front of it until the rest arrives or the reply ends. These rules only decide
/// when a character appears, never whether: a reply that has ended is shown in full.
struct Reveal {
    /// The part of the text that is on screen, in UTF-8 bytes (always the end of a character).
    private(set) var shown: Int
    private var seen: Int
    private var carry = 0.0
    private var rate = 0.0
    private var last: Double
    private var deadline = 0.0

    /// Starts with all of `text` shown: what is there when a reply is first seen isn't typed out
    /// again. `now` is in milliseconds, like every time in here.
    init(text: String, now: Double) {
        let count = text.utf8.count
        shown = count
        seen = count
        last = now
    }

    func isComplete(_ text: String) -> Bool {
        shown >= text.utf8.count
    }

    /// The part of `text` that is on screen.
    func visible(_ text: String) -> String {
        if isComplete(text) { return text }
        return String(text[..<Reveal.index(in: text, utf8Offset: shown)])
    }

    mutating func showAll(_ text: String) {
        shown = text.utf8.count
        seen = shown
        carry = 0
    }

    /// One frame: shows more of `text`. `ended`: the reply is complete, nothing will be added.
    mutating func step(_ text: String, now: Double, ended: Bool) {
        let total = text.utf8.count
        let elapsed = max(0, now - last)
        last = now
        if shown > total { shown = total }
        if seen > total { seen = total }
        let arrived = seen < total ? text[Reveal.index(in: text, utf8Offset: seen)...].count : 0
        rate = Typewriter.arrivalRate(rate, arrived: Double(arrived), dtMs: elapsed)
        seen = total
        guard shown < total else {
            carry = 0
            return
        }
        // (A letter is at most a few bytes: far more bytes than the limit is certainly too many letters.)
        if total - shown > Typewriter.snapCharacters * 8 {
            showAll(text)
            return
        }
        let start = Reveal.index(in: text, utf8Offset: shown)
        let backlog = text[start...].count
        if backlog > Typewriter.snapCharacters {
            showAll(text)
            return
        }
        if !ended {
            deadline = 0
        } else if deadline == 0 {
            deadline = now + Typewriter.finishMs
        }
        let dt = min(Typewriter.maxFrameMs, elapsed)
        let timeLeft = ended ? deadline - now + dt : Double.infinity
        let budget = carry + Typewriter.paceStep(backlog: Double(backlog), dtMs: dt, rate: rate, finishMs: timeLeft)
        let whole = Int(budget)
        guard whole >= 1 else {
            carry = budget
            return
        }
        var index = start
        var taken = 0
        var waiting = false
        while taken < whole && index < text.endIndex {
            guard let end = Reveal.unitEnd(in: text, from: index, ended: ended) else {
                waiting = true
                break
            }
            taken += text.distance(from: index, to: end)
            index = end
        }
        shown = text.utf8.distance(from: text.startIndex, to: index)
        // A unit longer than the budget is not owed back, and nothing is saved up while waiting.
        carry = !waiting && taken == whole ? budget - Double(whole) : 0
    }

    private static func index(in text: String, utf8Offset: Int) -> String.Index {
        let utf8 = text.utf8
        return utf8.index(utf8.startIndex, offsetBy: utf8Offset, limitedBy: utf8.endIndex) ?? utf8.endIndex
    }

    /// The end of the unit that starts at `index` (which is before the end of `text`), or nil to
    /// wait for more text.
    private static func unitEnd(in text: String, from index: String.Index, ended: Bool) -> String.Index? {
        let rest = text[index...]
        let first = text[index]
        let next = text.index(after: index)

        // A code fence line or a table row appears whole.
        if index == text.startIndex || text[text.index(before: index)].isNewline {
            let body = rest.drop(while: { $0 == " " || $0 == "\t" })
            if body.hasPrefix("```") || body.hasPrefix("~~~") || body.hasPrefix("|") {
                if let lineEnd = body.firstIndex(where: { $0.isNewline }) {
                    return text.index(after: lineEnd)
                }
                return ended ? text.endIndex : nil
            }
            // "`" or "``" and nothing after it yet: this may become a code fence.
            if !ended, let marker = body.first, marker == "`" || marker == "~",
               body.dropFirst(2).isEmpty, body.allSatisfy({ $0 == marker }) {
                return nil
            }
        }

        // Markers together with the first character they apply to ("**b", "`c").
        if first == "*" || first == "_" || first == "~" || first == "`" {
            var end = next
            while end < text.endIndex && text[end] == first {
                end = text.index(after: end)
            }
            if end == text.endIndex {
                return ended ? end : nil
            }
            return text[end].isNewline ? end : text.index(after: end)
        }

        // What a link hides: "](https://…)" appears in one step.
        if first == "]" {
            if next == text.endIndex {
                return ended ? next : nil
            }
            if text[next] == "(" {
                let lineEnd = rest.firstIndex(where: { $0.isNewline })
                let limit = lineEnd ?? text.endIndex
                if let close = text[next..<limit].firstIndex(of: ")") {
                    return text.index(after: close)
                }
                if lineEnd == nil && !ended {
                    return nil
                }
            }
            return next
        }

        // The last character so far may still grow (an emoji waiting for its other half).
        if next == text.endIndex && !ended && mayGrow(first) {
            return nil
        }
        return next
    }

    private static func mayGrow(_ character: Character) -> Bool {
        character.unicodeScalars.contains { scalar in
            scalar.value == 0x200D || (scalar.value >= 0x1F1E6 && scalar.value <= 0x1F1FF) || scalar.properties.isEmojiPresentation
        }
    }
}
