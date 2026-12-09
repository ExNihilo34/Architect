import SwiftUI

/// The one work row of a reply that used tools (design 1.1, "The work row"). It takes the place of
/// the Thinking row for that reply; a reply without steps keeps `ThinkingView`.
///
/// While the reply is written it shows one live label (the thing happening now); when it is
/// finished, the PC's summary (`stepsSummary`) with a chevron. Opened, it is one timeline in the
/// order things happened: thinking passages and step lines, then every source with its number.
/// A step change is said once by `ChatController` (never letter by letter).
@MainActor
struct WorkRowView: View {
    let message: ChatMessage
    /// Answer text has come after the last step on screen (the label stops saying "Thinking…").
    let writing: Bool
    @Binding var expanded: Bool

    private var label: StepMerge.WorkLabel {
        StepMerge.workLabel(
            stepsSummary: message.stepsSummary,
            live: message.pending,
            steps: message.steps,
            writing: writing,
            thinkingMs: message.stats?.thinkingMs ?? 0
        )
    }

    var body: some View {
        let label = self.label
        VStack(alignment: .leading, spacing: Theme.Space.xs) {
            Button {
                withAnimation(Theme.Motion.menu) {
                    expanded.toggle()
                }
            } label: {
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Image(systemName: StepMerge.rowSymbol(message.steps))
                        .font(.footnote.weight(Theme.iconWeight))
                        .foregroundStyle(Theme.textTertiary)
                    labelView(label)
                        .font(.subheadline)
                        .multilineTextAlignment(.leading)
                        .lineLimit(3)
                    Image(systemName: "chevron.right")
                        .font(.caption.weight(Theme.iconWeight))
                        .foregroundStyle(Theme.textTertiary)
                        .rotationEffect(.degrees(expanded ? 90 : 0))
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(label.text)
            .accessibilityHint(expanded ? "Hides the steps" : "Shows the steps")

            if expanded {
                WorkTimeline(message: message)
                    .transition(.opacity)
            }
        }
    }

    @ViewBuilder
    private func labelView(_ label: StepMerge.WorkLabel) -> some View {
        if label.live {
            ShimmerText(text: label.text, active: true)
                .foregroundStyle(Theme.textSecondary)
        } else {
            WorkRowView.summary(label.text)
        }
    }

    /// The summary with the phrase that says web search failed in the warning colour. (It also
    /// says so in words, so nothing depends on the colour alone.)
    static func summary(_ text: String) -> Text {
        let parts = StepMerge.summaryParts(text)
        guard let first = parts.first else {
            return Text(verbatim: text).foregroundColor(Theme.textSecondary)
        }
        let separator = Text(verbatim: " · ").foregroundColor(Theme.textTertiary)
        var line = Text(verbatim: first.text).foregroundColor(first.failed ? Theme.warning : Theme.textSecondary)
        for part in parts.dropFirst() {
            let piece = Text(verbatim: part.text).foregroundColor(part.failed ? Theme.warning : Theme.textSecondary)
            // Interpolation instead of `Text + Text` (deprecated in the iOS 26 SDK).
            line = Text("\(line)\(separator)\(piece)")
        }
        return line
    }
}

/// The opened work row: thinking passages and step lines in the order they happened, then the
/// numbered list of every source of the reply.
private struct WorkTimeline: View {
    let message: ChatMessage

    var body: some View {
        let items = StepMerge.timeline(reasoning: message.reasoning, steps: message.steps)
        let sources = StepMerge.ordered(message.sources)
        VStack(alignment: .leading, spacing: Theme.Space.xs) {
            ForEach(items) { item in
                switch item.kind {
                case .thinking(let text):
                    Text(verbatim: text)
                        .font(.subheadline)
                        .foregroundStyle(Theme.textSecondary)
                        .lineSpacing(3)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.vertical, 2)
                case .step(let step):
                    StepLine(step: step)
                }
            }
            if !sources.isEmpty {
                SourceList(sources: sources)
                    .padding(.top, Theme.Space.xxs)
            }
        }
        .padding(.leading, Theme.Space.sm)
        .overlay(alignment: .leading) {
            Rectangle()
                .fill(Theme.borderStrong)
                .frame(width: 2)
        }
    }
}

/// One step: icon, title, detail (the query, the site, the file name, the screen action), then the
/// result on the right, or the error under it in the warning colour. All of it is the PC's text
/// and drawn as plain text.
private struct StepLine: View {
    let step: ToolStep

    private var status: String { step.shownStatus }

    private var title: String {
        let text = step.title.trimmingCharacters(in: .whitespacesAndNewlines)
        return text.isEmpty ? "Used a tool" : text
    }

    private var detail: String { step.detail.trimmingCharacters(in: .whitespacesAndNewlines) }

    private var result: String {
        if status == "stopped" { return "Stopped" }
        if step.failed { return "" }
        return step.result.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var errorText: String {
        step.failed ? step.error.trimmingCharacters(in: .whitespacesAndNewlines) : ""
    }

    /// The question on the PC's bar, when it says more than the detail does.
    private var ask: String {
        guard status == "waiting" else { return "" }
        let text = step.ask.trimmingCharacters(in: .whitespacesAndNewlines)
        return text == detail ? "" : text
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(alignment: .firstTextBaseline, spacing: Theme.Space.xs) {
                Image(systemName: step.symbol)
                    .font(.footnote.weight(Theme.iconWeight))
                    .foregroundStyle(step.failed ? Theme.warning : Theme.textTertiary)
                    .frame(width: 18)
                VStack(alignment: .leading, spacing: 1) {
                    Text(verbatim: title)
                        .font(.subheadline)
                        .foregroundStyle(Theme.text)
                        .fixedSize(horizontal: false, vertical: true)
                    if !detail.isEmpty {
                        Text(verbatim: detail)
                            .font(.footnote)
                            .foregroundStyle(Theme.textSecondary)
                            .lineLimit(2)
                            .truncationMode(.tail)
                    }
                }
                Spacer(minLength: Theme.Space.xs)
                if step.isActive {
                    PulsingDot(color: Theme.accent, size: 6)
                } else if !result.isEmpty {
                    Text(verbatim: result)
                        .font(Theme.Typeface.meta)
                        .foregroundStyle(Theme.textTertiary)
                        .lineLimit(1)
                }
            }
            if !errorText.isEmpty {
                Text(verbatim: errorText)
                    .font(.footnote)
                    .foregroundStyle(Theme.warning)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.leading, 26)
            }
            if !ask.isEmpty {
                Text(verbatim: ask)
                    .font(.footnote)
                    .foregroundStyle(Theme.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.leading, 26)
            }
            if status == "waiting" && step.kind == "screen" {
                Text(verbatim: StepMerge.screenWaiting)
                    .font(.footnote)
                    .foregroundStyle(Theme.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.leading, 26)
            }
        }
        .padding(.vertical, 4)
        .frame(minHeight: 32, alignment: .leading)
        .accessibilityElement(children: .combine)
    }
}

/// Every source of a reply with its number, at the end of the opened work row.
private struct SourceList: View {
    let sources: [Source]
    @Environment(\.openURL) private var openURL

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text("Sources")
                .font(.caption.weight(.medium))
                .foregroundStyle(Theme.textTertiary)
                .accessibilityAddTraits(.isHeader)
            ForEach(sources) { source in
                row(source)
            }
        }
    }

    @ViewBuilder
    private func row(_ source: Source) -> some View {
        let name = StepMerge.sourceName(source)
        let title = source.title.trimmingCharacters(in: .whitespacesAndNewlines)
        let content = HStack(alignment: .firstTextBaseline, spacing: Theme.Space.xs) {
            Text(verbatim: "\(source.n)")
                .font(Theme.Typeface.meta)
                .foregroundStyle(Theme.textTertiary)
                .frame(minWidth: 18, alignment: .trailing)
            VStack(alignment: .leading, spacing: 1) {
                Text(verbatim: name)
                    .font(.footnote)
                    .foregroundStyle(Theme.textSecondary)
                    .lineLimit(1)
                if source.kind == "web" && !title.isEmpty {
                    Text(verbatim: title)
                        .font(.footnote)
                        .foregroundStyle(Theme.textTertiary)
                        .lineLimit(1)
                }
            }
            Spacer(minLength: 0)
        }
        .frame(minHeight: 32)
        if let url = StepMerge.webURL(source) {
            Button {
                openURL(url)
            } label: {
                content
                    .frame(minHeight: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(Text(verbatim: "Source \(source.n): \(name)"))
            .accessibilityHint("Opens the page in your browser")
        } else {
            content
                .accessibilityElement(children: .ignore)
                .accessibilityLabel(Text(verbatim: "Source \(source.n): \(name)"))
        }
    }
}
