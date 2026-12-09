import SwiftUI

/// A message plus the presentation facts that depend on its neighbours.
struct MessageRowModel: Identifiable, Equatable {
    let message: ChatMessage
    let showModelLabel: Bool
    let isLast: Bool
    /// A reply with steps that is being written: answer text has come after its last step.
    var writing = false
    /// The live link rule: the addresses this reply may link to while it is written (nil: all).
    var allowedLinks: Set<String>? = nil
    /// What the message offers (copy, edit, thumbs, Retry, delete, versions).
    var actions = MessageRules.Actions()
    /// "Read aloud" is offered on replies (Architect's voice is there, or can be downloaded).
    var readAloud = false
    /// This reply is being read aloud.
    var reading = false

    var id: String { message.id }
}

/// The scrolling list of messages. A turn starts with the person's message at the top of the
/// screen; its reply grows below it and the screen stays where it is, so the reply can be read
/// from its start while the rest is still coming (it never follows the reply's end). Under a reply
/// shorter than the screen, blank space keeps the message in its place. When the end of the
/// conversation is out of view, a round "jump to latest" button appears; it goes to the end once.
struct ConversationView: View {
    @Environment(AppModel.self) private var app
    let controller: ChatController
    @State private var isAtBottom = true

    private static let endID = "conversation-end"
    private static let turnID = "conversation-turn"
    private static let rowSpacing: CGFloat = 28
    /// Room above the turn's message when it is at the top of the screen.
    private static let turnGap: CGFloat = 14

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                let split = Self.split(rows, at: controller.turnAnchor)
                LazyVStack(alignment: .leading, spacing: Self.rowSpacing) {
                    ForEach(split.before) { row in
                        // Equatable: while a reply streams, only the row that changed is redrawn
                        // (and only its markdown parsed again), not every visible message.
                        MessageRow(row: row, controller: controller)
                            .equatable()
                            .id(row.id)
                    }
                    if !split.turn.isEmpty {
                        turn(split.turn)
                    }
                    Color.clear
                        .frame(height: 1)
                        .id(Self.endID)
                        .onAppear {
                            if !EndTracking.precise { isAtBottom = true }
                        }
                        .onDisappear {
                            if !EndTracking.precise { isAtBottom = false }
                        }
                }
                .padding(.horizontal, Theme.Space.md)
                .padding(.top, Theme.Space.lg)
                .padding(.bottom, Theme.Space.xs)
                .frame(maxWidth: 768)
                .frame(maxWidth: .infinity)
            }
            .scrollDismissesKeyboard(.interactively)
            .modifier(StartAtEnd())
            .modifier(EndTracking(isAtBottom: $isAtBottom))
            .onAppear {
                // A chat opened while its reply is being written shows that turn; otherwise its end.
                let toTurn = controller.turnAnchor != nil
                DispatchQueue.main.async {
                    if toTurn {
                        proxy.scrollTo(Self.turnID, anchor: .top)
                    } else {
                        proxy.scrollTo(Self.endID, anchor: .bottom)
                    }
                }
            }
            .onChange(of: controller.turnCount) { _, _ in
                let start = controller.turnStart
                // A turn started on another device moves the page only for someone reading the end.
                if start == .elsewhere && !isAtBottom { return }
                // (Once the turn's blank space is laid out.)
                DispatchQueue.main.async {
                    if start == .opened {
                        proxy.scrollTo(Self.turnID, anchor: .top)
                    } else {
                        withAnimation(Theme.Motion.drawer) {
                            proxy.scrollTo(Self.turnID, anchor: .top)
                        }
                    }
                }
            }
            .overlay(alignment: .bottom) {
                if !isAtBottom {
                    JumpToBottomButton {
                        withAnimation(Theme.Motion.drawer) {
                            proxy.scrollTo(Self.endID, anchor: .bottom)
                        }
                    }
                    .padding(.bottom, Theme.Space.sm)
                    .transition(.opacity.combined(with: .scale(scale: 0.9)))
                }
            }
            .animation(Theme.Motion.menu, value: isAtBottom)
        }
        // Only http, https and mailto addresses are ever opened from a reply.
        .environment(\.openURL, OpenURLAction { url in
            SafeLink.mayOpen(url) ? .systemAction : .discarded
        })
    }

    /// The latest turn: its message and what follows. It is at least as tall as the screen
    /// (less the room the end marker takes), so its message can sit at the top with the reply
    /// below it, however short the reply is.
    private func turn(_ rows: [MessageRowModel]) -> some View {
        ZStack(alignment: .top) {
            Color.clear
                .containerRelativeFrame(.vertical) { length, _ in
                    max(0, length - Self.rowSpacing - 1 - Theme.Space.xs)
                }
            VStack(alignment: .leading, spacing: 0) {
                Color.clear
                    .frame(height: Self.turnGap)
                    .id(Self.turnID)
                VStack(alignment: .leading, spacing: Self.rowSpacing) {
                    ForEach(rows) { row in
                        MessageRow(row: row, controller: controller)
                            .equatable()
                            .id(row.id)
                    }
                }
            }
        }
        // The marker above the message sits in the space between rows.
        .padding(.top, -Self.turnGap)
    }

    /// The rows before the turn's message, and the turn (its message and what follows).
    static func split(_ rows: [MessageRowModel], at anchor: String?) -> (before: [MessageRowModel], turn: [MessageRowModel]) {
        guard let anchor, let index = rows.firstIndex(where: { $0.id == anchor }) else { return (rows, []) }
        return (Array(rows[..<index]), Array(rows[index...]))
    }

    private var rows: [MessageRowModel] {
        let messages = controller.visibleMessages
        let readAloud = TalkRules.readAloudShown(features: app.features, speech: app.status?.speech)
        let reading = controller.readingId
        var result: [MessageRowModel] = []
        result.reserveCapacity(messages.count)
        var lastModel = ""
        for (index, message) in messages.enumerated() {
            var showLabel = false
            if !message.isUser {
                let name = message.modelName
                showLabel = !name.isEmpty && !lastModel.isEmpty && name != lastModel
                if !name.isEmpty {
                    lastModel = name
                }
            }
            var row = MessageRowModel(message: message, showModelLabel: showLabel, isLast: index == messages.count - 1)
            if message.pending && !message.isUser {
                if !message.steps.isEmpty {
                    row.writing = controller.answerFollowsSteps(message)
                }
                row.allowedLinks = controller.allowedLinks(for: message)
            }
            row.actions = controller.actions(for: message)
            if !message.isUser {
                row.readAloud = readAloud && !message.pending && !message.content.isEmpty
                row.reading = reading == message.id
            }
            result.append(row)
        }
        return result
    }
}

/// Whether the end of the conversation is in view. From iOS 18 the scroll view reports exactly
/// where it is; on iOS 17 the end marker's appearing and disappearing tells (a little early).
private struct EndTracking: ViewModifier {
    @Binding var isAtBottom: Bool

    static var precise: Bool {
        if #available(iOS 18.0, *) { return true }
        return false
    }

    func body(content: Content) -> some View {
        if #available(iOS 18.0, *) {
            content.onScrollGeometryChange(for: Bool.self) { geometry in
                let end = geometry.contentSize.height + geometry.contentInsets.bottom
                return end - (geometry.contentOffset.y + geometry.containerSize.height) < 48
            } action: { _, atEnd in
                if atEnd != isAtBottom {
                    isAtBottom = atEnd
                }
            }
        } else {
            content
        }
    }
}

/// A conversation opens at its end. (On iOS 17, where the scroll view can't be told to start
/// there without also following the end as it grows, ConversationView scrolls there on appear.)
private struct StartAtEnd: ViewModifier {
    func body(content: Content) -> some View {
        if #available(iOS 18.0, *) {
            content.defaultScrollAnchor(.bottom, for: .initialOffset)
        } else {
            content
        }
    }
}

private struct JumpToBottomButton: View {
    var action: () -> Void

    var body: some View {
        Button(action: action) {
            Image(systemName: "arrow.down")
                .font(.subheadline.weight(Theme.iconWeight))
                .imageScale(.medium)
                .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
                .foregroundStyle(Theme.textSecondary)
                .frame(width: 32, height: 32)
                .background(Circle().fill(Theme.surfaceRaised))
                .overlay(Circle().strokeBorder(Theme.border, lineWidth: 1))
                .shadow(color: Color.black.opacity(0.35), radius: 10, x: 0, y: 6)
                .frame(width: 44, height: 44)
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Jump to latest")
    }
}

/// One message: a bubble for you, full-width markdown for Architect.
struct MessageRow: View, Equatable {
    let row: MessageRowModel
    let controller: ChatController

    /// Redraw only when this message (or its neighbour-derived facts) changed. Views inside
    /// that read live controller state (e.g. Retry's enabled state) observe it themselves.
    nonisolated static func == (lhs: MessageRow, rhs: MessageRow) -> Bool {
        lhs.row == rhs.row && lhs.controller === rhs.controller
    }

    var body: some View {
        if row.message.isFromArchitect {
            ArchitectNote(message: row.message)
        } else if row.message.isUser {
            UserBubble(row: row, controller: controller)
        } else {
            AssistantMessage(row: row, controller: controller)
        }
    }
}
