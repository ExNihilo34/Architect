import SwiftUI

/// A new chat: the mark, a greeting that briefly "decodes" into place, and suggestion chips.
struct EmptyChatView: View {
    @Environment(AppModel.self) private var app
    let controller: ChatController
    var focus: FocusState<Bool>.Binding

    private struct Suggestion: Identifiable {
        let id: String
        let icon: String
        let prompt: String
    }

    private static let suggestions: [Suggestion] = [
        Suggestion(id: "Explain a concept", icon: "graduationcap", prompt: "Explain this in simple terms: "),
        Suggestion(id: "Write code", icon: "chevron.left.forwardslash.chevron.right", prompt: "Write code that "),
        Suggestion(id: "Summarize text", icon: "text.alignleft", prompt: "Summarize this text:\n\n"),
        Suggestion(id: "Brainstorm ideas", icon: "lightbulb", prompt: "Brainstorm ideas for "),
    ]

    private var projectName: String? {
        app.projectName(controller.projectId)
    }

    var body: some View {
        GeometryReader { proxy in
            ScrollView {
                VStack(spacing: 0) {
                    LogoMark(size: 28)
                        .padding(.bottom, Theme.Space.lg)
                    DecodeText(text: app.greeting)
                        .padding(.bottom, projectName == nil ? Theme.Space.xxl : Theme.Space.sm)
                    if let projectName {
                        // A new chat in a project: its instructions and files come with it.
                        HStack(spacing: 6) {
                            Image(systemName: "folder")
                                .font(.footnote.weight(Theme.iconWeight))
                                .foregroundStyle(Theme.textTertiary)
                            Text(verbatim: projectName)
                                .font(.footnote)
                                .foregroundStyle(Theme.textSecondary)
                                .lineLimit(1)
                        }
                        .padding(.bottom, Theme.Space.xxl)
                        .accessibilityElement(children: .combine)
                        .accessibilityLabel(Text(verbatim: "In the project \(projectName)"))
                    }
                    chips
                }
                .frame(maxWidth: 560)
                .padding(.horizontal, Theme.Space.xl)
                .padding(.bottom, Theme.Space.xxxl)
                .frame(maxWidth: .infinity, minHeight: proxy.size.height)
            }
            .scrollBounceBehavior(.basedOnSize)
            .scrollDismissesKeyboard(.interactively)
        }
    }

    private var chips: some View {
        LazyVGrid(
            columns: [
                GridItem(.flexible(), spacing: Theme.Space.xs),
                GridItem(.flexible(), spacing: Theme.Space.xs),
            ],
            spacing: Theme.Space.xs
        ) {
            ForEach(EmptyChatView.suggestions) { suggestion in
                Button {
                    controller.draft = suggestion.prompt
                    focus.wrappedValue = true
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: suggestion.icon)
                            .font(.footnote.weight(Theme.iconWeight))
                            .foregroundStyle(Theme.textTertiary)
                        Text(suggestion.id)
                            .font(.footnote)
                            .foregroundStyle(Theme.textSecondary)
                            .lineLimit(1)
                            .minimumScaleFactor(0.85)
                    }
                    .padding(.horizontal, Theme.Space.sm)
                    .frame(maxWidth: .infinity, minHeight: 40)
                    .contentShape(Capsule())
                }
                .buttonStyle(ChipButtonStyle())
            }
        }
    }
}

/// Outline chip with a soft pressed fill.
private struct ChipButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .background(Capsule().fill(configuration.isPressed ? Theme.active : Color.clear))
            .overlay(Capsule().strokeBorder(Theme.border, lineWidth: 1))
            .animation(Theme.Motion.quick, value: configuration.isPressed)
    }
}

/// The greeting: characters resolve from random glyphs into the final text, left to right,
/// within about 450 ms. Instant under Reduce Motion.
struct DecodeText: View {
    let text: String
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var start = Date()
    @State private var finished = false

    private static let duration = 0.45
    private static let glyphs: [Character] = Array("ｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅﾆﾇﾈﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜ0123456789")

    var body: some View {
        Group {
            if finished || reduceMotion {
                Text(text)
                    .font(Theme.Typeface.greeting)
            } else {
                TimelineView(.animation(minimumInterval: 1.0 / 30.0)) { timeline in
                    scrambled(at: timeline.date)
                        .font(Theme.Typeface.greeting)
                }
            }
        }
        .foregroundStyle(Theme.text)
        .multilineTextAlignment(.center)
        .tracking(-0.3)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(text)
        .accessibilityAddTraits(.isHeader)
        .task {
            start = Date()
            try? await Task.sleep(nanoseconds: UInt64(DecodeText.duration * 1_000_000_000) + 60_000_000)
            finished = true
        }
    }

    private func scrambled(at date: Date) -> Text {
        let characters = Array(text)
        let elapsed = max(0, date.timeIntervalSince(start))
        let progress = min(1, elapsed / DecodeText.duration)
        let revealed = min(characters.count, Int(Double(characters.count) * progress))
        let tick = Int(elapsed * 30)
        var tail = ""
        if revealed < characters.count {
            for index in revealed..<characters.count {
                let character = characters[index]
                if character == " " {
                    tail.append(" ")
                } else {
                    tail.append(DecodeText.glyphs[(index &* 7 &+ tick &* 13) % DecodeText.glyphs.count])
                }
            }
        }
        let head = Text(verbatim: String(characters.prefix(revealed)))
        let scramble = Text(verbatim: tail)
            .font(Theme.Typeface.greetingGlyph)
            .foregroundColor(Theme.textTertiary)
        // Interpolation instead of `Text + Text` (deprecated in the iOS 26 SDK).
        return Text("\(head)\(scramble)")
    }
}
