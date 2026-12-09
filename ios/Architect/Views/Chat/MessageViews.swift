import SwiftUI

/// What Architect sent itself in a project chat or a thread (the task, "go on", a thread's
/// report): a quiet note across the conversation, not a bubble of the person.
struct ArchitectNote: View {
    let message: ChatMessage

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(message.architectLabel)
                .font(.footnote.weight(.semibold))
                .foregroundStyle(Theme.textSecondary)
            if message.via != "architect:go-on" && !message.content.isEmpty {
                Text(verbatim: message.content)
                    .font(.subheadline)
                    .foregroundStyle(Theme.textSecondary)
                    .lineSpacing(2)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, Theme.Space.md)
        .padding(.vertical, 10)
        .background(
            RoundedRectangle(cornerRadius: Theme.Radius.bubble, style: .continuous)
                .strokeBorder(Theme.textTertiary.opacity(0.35), lineWidth: 1)
        )
        .accessibilityElement(children: .combine)
    }
}

/// Your message: a right-aligned surface bubble, with photos above the text. Long press: Copy,
/// Edit (send it again with new words; the earlier version stays) and Delete. Under a message with
/// versions, ‹ 2 / 3 › goes between them.
struct UserBubble: View {
    let row: MessageRowModel
    let controller: ChatController
    @State private var editing = false
    @State private var confirmingDelete = false
    /// What deleting takes away, worked out when Delete is chosen.
    @State private var deleteText = ""

    private var message: ChatMessage { row.message }

    var body: some View {
        HStack(alignment: .top, spacing: 0) {
            Spacer(minLength: 56)
            VStack(alignment: .trailing, spacing: Theme.Space.xxs) {
                VStack(alignment: .trailing, spacing: Theme.Space.xs) {
                    if !message.images.isEmpty {
                        MessageImages(message: message)
                    }
                    if !message.content.isEmpty {
                        Text(message.content)
                            .font(.body)
                            .foregroundStyle(Theme.text)
                            .lineSpacing(3)
                            .padding(.horizontal, Theme.Space.md)
                            .padding(.vertical, 10)
                            .background(
                                RoundedRectangle(cornerRadius: Theme.Radius.bubble, style: .continuous)
                                    .fill(Theme.surface)
                            )
                            .contentShape(.contextMenuPreview, RoundedRectangle(cornerRadius: Theme.Radius.bubble, style: .continuous))
                    }
                }
                .contextMenu { menu }
                .accessibilityElement(children: .combine)
                .accessibilityLabel("You: \(message.content)")
                .accessibilityActions { voiceOverActions }
                if row.actions.versions, let versions = MessageRules.versions(message) {
                    VersionSwitcher(versions: versions, busy: controller.isGenerating || controller.isSending) { index in
                        Task { @MainActor in await controller.showVersion(message, index) }
                    }
                    // Lines the last arrow up with the bubble's edge (its touch area is wider).
                    .padding(.trailing, -6)
                }
            }
        }
        .sheet(isPresented: $editing) {
            EditMessageSheet(original: message.content, hasImages: !message.images.isEmpty) { text in
                Task { @MainActor in _ = await controller.edit(message, to: text) }
            }
        }
        .confirmationDialog(MessageRules.Words.deleteTitle, isPresented: $confirmingDelete, titleVisibility: .visible) {
            Button(MessageRules.Words.delete, role: .destructive) {
                Task { @MainActor in await controller.delete(message) }
            }
            Button(MessageRules.Words.cancel, role: .cancel) {}
        } message: {
            Text(deleteText)
        }
    }

    @ViewBuilder
    private var menu: some View {
        if row.actions.copy {
            Button {
                controller.copy(message)
            } label: {
                Label(MessageRules.Words.copy, systemImage: "doc.on.doc")
            }
        }
        if row.actions.edit {
            Button {
                editing = true
            } label: {
                Label(MessageRules.Words.edit, systemImage: "pencil")
            }
        }
        if row.actions.delete {
            Button(role: .destructive) {
                askDelete()
            } label: {
                Label(MessageRules.Words.delete, systemImage: "trash")
            }
        }
    }

    @ViewBuilder
    private var voiceOverActions: some View {
        if row.actions.copy {
            Button(MessageRules.Words.copy) { controller.copy(message) }
        }
        if row.actions.edit {
            Button(MessageRules.Words.edit) { editing = true }
        }
        if row.actions.delete {
            Button(MessageRules.Words.delete) { askDelete() }
        }
    }

    private func askDelete() {
        deleteText = MessageRules.deleteText(messages: controller.visibleMessages, message: message)
        confirmingDelete = true
    }
}

/// ‹ 2 / 3 ›: the versions of a message (an edit, or Retry, keeps the earlier ones).
struct VersionSwitcher: View {
    let versions: MessageRules.Versions
    /// A reply is being written: versions can't be switched until it is done.
    var busy = false
    let show: (Int) -> Void

    var body: some View {
        HStack(spacing: 0) {
            Button {
                show(versions.index - 1)
            } label: {
                Image(systemName: "chevron.left")
                    .font(.caption.weight(.semibold))
            }
            .buttonStyle(IconButtonStyle())
            .disabled(busy || versions.index == 0)
            .accessibilityLabel(MessageRules.Words.previous)
            Text(versions.text)
                .font(Theme.Typeface.meta)
                .monospacedDigit()
                .foregroundStyle(Theme.textTertiary)
                .accessibilityLabel(versions.label)
            Button {
                show(versions.index + 1)
            } label: {
                Image(systemName: "chevron.right")
                    .font(.caption.weight(.semibold))
            }
            .buttonStyle(IconButtonStyle())
            .disabled(busy || versions.index >= versions.count - 1)
            .accessibilityLabel(MessageRules.Words.next)
        }
        .frame(height: 44)
        .accessibilityElement(children: .contain)
    }
}

/// "Edit your message": its words in a box; Send writes the reply again (the earlier version of
/// the message and its reply stay, behind ‹ ›).
struct EditMessageSheet: View {
    @Environment(\.dismiss) private var dismiss
    let original: String
    /// The message has photos: they go along, so the words may be left empty.
    let hasImages: Bool
    let send: (String) -> Void
    @State private var text = ""
    @FocusState private var focused: Bool

    private var trimmed: String { text.trimmingCharacters(in: .whitespacesAndNewlines) }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: Theme.Space.sm) {
                    TextField("Message", text: $text, axis: .vertical)
                        .font(.body)
                        .foregroundStyle(Theme.text)
                        .tint(Theme.accent)
                        .lineLimit(3...16)
                        .focused($focused)
                        .padding(.horizontal, Theme.Space.sm)
                        .padding(.vertical, 10)
                        .background(
                            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                                .fill(Theme.surface)
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                                .strokeBorder(focused ? Theme.borderStrong : Theme.border, lineWidth: 1)
                        )
                        .accessibilityLabel("Message")
                    Text(MessageRules.Words.editHint)
                        .font(.footnote)
                        .foregroundStyle(Theme.textTertiary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .padding(Theme.Space.md)
            }
            .scrollDismissesKeyboard(.interactively)
            .background(Theme.bg)
            .navigationTitle(MessageRules.Words.editTitle)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(MessageRules.Words.cancel) { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(MessageRules.Words.send) {
                        send(trimmed)
                        dismiss()
                    }
                    .fontWeight(.semibold)
                    .disabled(trimmed.isEmpty && !hasImages)
                }
            }
            .toolbarBackground(Theme.bg, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
        }
        .onAppear {
            text = original
            focused = true
        }
        .presentationDetents([.medium, .large])
        .presentationDragIndicator(.visible)
        .presentationBackground(Theme.bg)
        .presentationCornerRadius(Theme.Radius.dialog)
    }
}

/// Thumbnails of the photos attached to a message.
private struct MessageImages: View {
    let message: ChatMessage

    var body: some View {
        HStack(spacing: Theme.Space.xs) {
            ForEach(message.images.indices, id: \.self) { index in
                thumbnail(at: index)
            }
        }
    }

    @ViewBuilder
    private func thumbnail(at index: Int) -> some View {
        if let image = ImageCache.shared.image(for: message.images[index], key: "\(message.id)-\(index)") {
            Image(uiImage: image)
                .resizable()
                .scaledToFill()
                .frame(width: message.images.count == 1 ? 180 : 96, height: message.images.count == 1 ? 180 : 96)
                .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
                .overlay(
                    RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                        .strokeBorder(Theme.border, lineWidth: 1)
                )
                .accessibilityLabel("Photo")
        }
    }
}

/// Architect's reply: model label, the work row (a reply that used tools) or the thinking, markdown,
/// streaming dot, then (once it is on screen in full) sources, notices (error, stopped, cut off),
/// actions and stats. Long press: Copy, Retry and Delete.
struct AssistantMessage: View {
    @Environment(AppModel.self) private var app
    let row: MessageRowModel
    let controller: ChatController
    /// The work row is open (also opened by "+n results" in the Sources row).
    @State private var workOpen = false
    /// The thumbs up or down sheet that is open.
    @State private var feedback: FeedbackAsk? = nil
    @State private var confirmingDelete = false
    @State private var deleteText = ""
    @State private var askingReadSetup = false

    private var message: ChatMessage { row.message }

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.sm) {
            if row.showModelLabel {
                Text(message.modelName)
                    .font(.caption)
                    .foregroundStyle(Theme.textTertiary)
            }
            if !message.steps.isEmpty {
                WorkRowView(message: message, writing: row.writing, expanded: $workOpen)
            } else if !message.reasoning.isEmpty {
                ThinkingView(message: message)
            }
            if !message.content.isEmpty {
                MarkdownView(text: message.content, allowed: row.allowedLinks)
            }
            if message.pending {
                WaitingIndicator(showLoading: message.content.isEmpty && message.reasoning.isEmpty && message.steps.isEmpty)
            } else {
                footer
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .contextMenu { menu }
        .sheet(item: $feedback) { ask in
            FeedbackSheet(value: ask.value) {
                skipped(ask)
            } save: { reasons, note in
                saveFeedback(ask, reasons: reasons, note: note)
            }
        }
        .confirmationDialog(MessageRules.Words.deleteTitle, isPresented: $confirmingDelete, titleVisibility: .visible) {
            Button(MessageRules.Words.delete, role: .destructive) {
                Task { @MainActor in await controller.delete(message) }
            }
            Button(MessageRules.Words.cancel, role: .cancel) {}
        } message: {
            Text(deleteText)
        }
        .alert(TalkRules.Words.readSetupTitle, isPresented: $askingReadSetup) {
            Button(TalkRules.Words.setupConfirm) {
                Task { @MainActor in await app.installSpeech() }
            }
            Button("Not now", role: .cancel) {}
        } message: {
            Text(readSetupMessage)
        }
    }

    @ViewBuilder
    private var menu: some View {
        if row.actions.copy {
            Button {
                controller.copy(message)
            } label: {
                Label(MessageRules.Words.copy, systemImage: "doc.on.doc")
            }
        }
        if row.actions.retry {
            Button {
                retry()
            } label: {
                Label(MessageRules.Words.retry, systemImage: "arrow.clockwise")
            }
        }
        if row.actions.delete {
            Button(role: .destructive) {
                deleteText = MessageRules.deleteText(messages: controller.visibleMessages, message: message)
                confirmingDelete = true
            } label: {
                Label(MessageRules.Words.delete, systemImage: "trash")
            }
        }
    }

    /// A stopped screen run says why in its notice ("Screen control stopped: ..."): that line only.
    private var screenStopped: Bool {
        message.wasStopped && message.notices.contains { $0.hasPrefix("Screen control stopped:") }
    }

    /// The level the PC suggests for a reply that thought until it ran out of room ("" = none).
    private var retryLevel: String {
        guard app.hasEffort, !message.error.isEmpty, !message.wasStopped, Effort.isLevel(message.retryEffort) else { return "" }
        return message.retryEffort
    }

    @ViewBuilder
    private var footer: some View {
        if !message.sources.isEmpty {
            SourcesRow(sources: message.sources, projectId: controller.projectId) {
                withAnimation(Theme.Motion.menu) {
                    workOpen = true
                }
            }
        }
        if !message.notices.isEmpty {
            NoticeLines(notices: message.notices)
        }
        if message.wasStopped {
            if !screenStopped {
                Text("Stopped")
                    .font(.footnote)
                    .foregroundStyle(Theme.textTertiary)
            }
        } else if !message.error.isEmpty {
            ReplyErrorNotice(
                text: message.error,
                canRetry: row.isLast && !controller.isGenerating,
                retryLevel: retryLevel
            ) { level in
                Task { @MainActor in await controller.retry(effort: level) }
            }
        } else if message.truncated {
            // The model ran out of room in the middle of the answer. The text is a normal reply.
            Text("This reply was cut off because the chat reached the model's context size. Start a new chat, or raise the context size in the model's settings on your PC.")
                .font(.footnote)
                .foregroundStyle(Theme.textSecondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        // The error notice has its own Retry, so the icon row only offers it otherwise.
        let failed = row.isLast && !message.error.isEmpty && !message.wasStopped
        MessageActions(
            row: row,
            retries: row.actions.retry && !failed,
            offersSearch: row.isLast && message.error.isEmpty && !message.content.isEmpty && message.steps.isEmpty,
            controller: controller,
            thumb: thumb,
            read: readTapped,
            retry: retry
        )
    }

    // MARK: Actions

    private func retry() {
        let reply = message
        let last = row.isLast
        Task { @MainActor in
            if last {
                await controller.retry()
            } else {
                await controller.retry(reply: reply)
            }
        }
    }

    /// A thumb was pressed. The one that is on already takes the rating back. A thumbs up counts at
    /// once and offers a note; a thumbs down asks what went wrong first (Skip saves it without).
    private func thumb(_ value: String) {
        let reply = message
        if MessageRules.reaction(reply)?.value == value {
            Task { @MainActor in
                if await controller.react(reply, value: "") {
                    UIAccessibility.post(notification: .announcement, argument: MessageRules.Words.undoReaction)
                }
            }
            return
        }
        Haptics.selection()
        if value == "up" {
            Task { @MainActor in
                guard await controller.react(reply, value: "up") else { return }
                UIAccessibility.post(notification: .announcement, argument: MessageRules.Words.good)
                feedback = FeedbackAsk(value: "up")
            }
        } else {
            feedback = FeedbackAsk(value: "down")
        }
    }

    /// Skip: a thumbs down is still saved, without words; a thumbs up already was.
    private func skipped(_ ask: FeedbackAsk) {
        guard ask.value == "down" else { return }
        let reply = message
        Task { @MainActor in _ = await controller.react(reply, value: "down") }
    }

    private func saveFeedback(_ ask: FeedbackAsk, reasons: [String], note: String) {
        let reply = message
        let wrote = !note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        Task { @MainActor in
            if await controller.react(reply, value: ask.value, reasons: reasons, note: note), ask.value == "down" || wrote {
                app.showToast(MessageRules.Words.thanks, icon: "checkmark.circle")
            }
        }
    }

    /// "Read aloud": says the reply in Architect's voice (tap again to stop); the first time, offers
    /// to download the voice to the PC.
    private func readTapped() {
        if row.reading {
            controller.stopReading()
            return
        }
        let speech = app.status?.speech
        switch TalkRules.speechAction(features: app.features, speech: speech) {
        case "speak":
            controller.readAloud(message)
        case "setup":
            askingReadSetup = true
        case "wait":
            app.showToast(TalkRules.Words.readInstalling(speech?.progress ?? 0), icon: "arrow.down.circle")
        case "off":
            app.showToast(TalkRules.Words.off, icon: "speaker.slash")
        default:
            let why = speech?.message ?? ""
            app.showToast(why.isEmpty ? TalkRules.Words.unavailable : why, icon: "speaker.slash", isError: true)
        }
    }

    private var readSetupMessage: String {
        let speech = app.status?.speech
        let failed = speech?.state == "failed" ? (speech?.message ?? "") : ""
        let words = TalkRules.Words.readSetupMessage(speech?.downloadMB ?? 0)
        return failed.isEmpty ? words : "\(failed) \(words)"
    }
}

/// A thumbs up or down sheet to show.
struct FeedbackAsk: Identifiable {
    let id = UUID()
    /// "up" or "down"
    let value: String
}

/// While a reply is coming: a gently pulsing dot (and model loading progress, if any).
private struct WaitingIndicator: View {
    @Environment(AppModel.self) private var app
    let showLoading: Bool

    var body: some View {
        HStack(spacing: Theme.Space.xs) {
            PulsingDot(color: Theme.accent, size: 8)
            if showLoading && app.isModelLoading {
                Text(app.statusSummary.text)
                    .font(.footnote)
                    .monospacedDigit()
                    .foregroundStyle(Theme.textTertiary)
            }
        }
        .frame(minHeight: 20)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Architect is writing")
    }
}

/// The row under a finished reply: ‹ versions ›, Copy, Read aloud, thumbs up and down, Retry and
/// "Search the web for this", with the stats line beside them when it fits (else below).
private struct MessageActions: View {
    let row: MessageRowModel
    /// Retry is offered here (a failed newest reply has it in its notice instead).
    let retries: Bool
    /// The newest reply, finished well without a tool: it may be written again with a search.
    let offersSearch: Bool
    let controller: ChatController
    let thumb: (String) -> Void
    let read: () -> Void
    let retry: () -> Void

    private var message: ChatMessage { row.message }

    var body: some View {
        // Small models often answer "I can't browse" with the tool in front of them: one tap
        // writes the reply again with a web search as its first step.
        let showsSearch = offersSearch && controller.webOn && !controller.isGenerating
        let stats = Format.stats(for: message)
        VStack(alignment: .leading, spacing: 0) {
            if showsSearch || stats.isEmpty {
                HStack(spacing: 0) {
                    buttons
                    Spacer(minLength: 0)
                }
                if showsSearch {
                    SearchWebButton(controller: controller)
                }
                if !stats.isEmpty {
                    // With the search button the row is full on a phone: the stats get their own line.
                    statsText(stats)
                        .padding(.leading, 12)
                }
            } else {
                // The stats beside the buttons when they fit, else on their own line.
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 0) {
                        buttons
                        statsText(stats)
                        Spacer(minLength: 0)
                    }
                    VStack(alignment: .leading, spacing: 0) {
                        HStack(spacing: 0) {
                            buttons
                            Spacer(minLength: 0)
                        }
                        statsText(stats)
                            .padding(.leading, 12)
                    }
                }
            }
        }
        // Lines the first icon up with the text above (its 44 pt touch area is wider).
        .padding(.leading, -12)
    }

    @ViewBuilder
    private var buttons: some View {
        let actions = row.actions
        if actions.versions, let versions = MessageRules.versions(message) {
            VersionSwitcher(versions: versions, busy: controller.isGenerating || controller.isSending) { index in
                Task { @MainActor in await controller.showVersion(message, index) }
            }
        }
        if actions.copy {
            Button {
                controller.copy(message)
            } label: {
                Image(systemName: "doc.on.doc")
            }
            .buttonStyle(IconButtonStyle())
            .accessibilityLabel(MessageRules.Words.copy)
        }
        if row.readAloud {
            Button(action: read) {
                Image(systemName: row.reading ? "stop.circle" : "speaker.wave.2")
                    .foregroundStyle(row.reading ? Theme.accent : Theme.textSecondary)
            }
            .buttonStyle(IconButtonStyle())
            .accessibilityLabel(row.reading ? TalkRules.Words.stopReading : TalkRules.Words.readAloud)
        }
        if actions.react {
            let reaction = MessageRules.reaction(message)?.value
            thumbButton("up", on: reaction == "up")
            thumbButton("down", on: reaction == "down")
        }
        if retries {
            Button(action: retry) {
                Image(systemName: "arrow.clockwise")
            }
            .buttonStyle(IconButtonStyle())
            .accessibilityLabel(MessageRules.Words.retry)
            .accessibilityHint(row.isLast ? "" : MessageRules.Words.retryOlder)
        }
    }

    private func thumbButton(_ value: String, on: Bool) -> some View {
        let up = value == "up"
        let name = up ? "hand.thumbsup" : "hand.thumbsdown"
        return Button {
            thumb(value)
        } label: {
            Image(systemName: on ? name + ".fill" : name)
                .foregroundStyle(on ? Theme.accent : Theme.textSecondary)
        }
        .buttonStyle(IconButtonStyle())
        .accessibilityLabel(up ? MessageRules.Words.good : MessageRules.Words.bad)
        .accessibilityAddTraits(on ? .isSelected : [])
        .accessibilityHint(on ? MessageRules.Words.undoReaction : "")
    }

    private func statsText(_ stats: String) -> some View {
        Text(stats)
            .font(Theme.Typeface.meta)
            .monospacedDigit()
            .foregroundStyle(Theme.textTertiary)
            .lineLimit(1)
            .truncationMode(.tail)
            .padding(.leading, Theme.Space.xs)
    }
}

/// "Search the web for this": a quiet button in the actions row.
private struct SearchWebButton: View {
    let controller: ChatController

    var body: some View {
        Button {
            Task { @MainActor in await controller.searchWeb() }
        } label: {
            HStack(spacing: 6) {
                Image(systemName: "globe")
                    .font(.footnote.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.textTertiary)
                Text("Search the web for this")
                    .font(.footnote)
                    .foregroundStyle(Theme.textSecondary)
                    .lineLimit(1)
            }
            .padding(.horizontal, Theme.Space.xs)
            .frame(minHeight: 28)
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(controller.isSending)
        .accessibilityHint("Writes the reply again, starting with a web search")
    }
}

/// An inline error under a reply, with Retry. A reply that thought until it ran out of room also
/// offers "Retry with Low thinking" (the level the PC suggests).
private struct ReplyErrorNotice: View {
    let text: String
    let canRetry: Bool
    /// The suggested thinking level ("" = none).
    var retryLevel: String = ""
    /// Retry; with a level, at that thinking level.
    var retry: (String?) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.xs) {
            HStack(alignment: .center, spacing: Theme.Space.sm) {
                Image(systemName: "exclamationmark.circle.fill")
                    .font(.subheadline.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.danger)
                Text(text)
                    .font(.subheadline)
                    .foregroundStyle(Theme.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: Theme.Space.xs)
                if canRetry && retryLevel.isEmpty {
                    chip("Retry", prominent: true) { retry(nil) }
                }
            }
            if canRetry && !retryLevel.isEmpty {
                // Two buttons don't fit beside the text on a phone: they get their own row.
                HStack(spacing: Theme.Space.xs) {
                    chip(Effort.retryLabel(retryLevel), prominent: true) { retry(retryLevel) }
                    chip("Retry", prominent: false) { retry(nil) }
                    Spacer(minLength: 0)
                }
                .padding(.leading, 28)
            }
        }
        .padding(.horizontal, Theme.Space.sm)
        .padding(.vertical, Theme.Space.xs)
        .frame(minHeight: 60)
        .background(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .fill(Theme.surface)
        )
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .strokeBorder(Theme.border, lineWidth: 1)
        )
    }

    private func chip(_ title: String, prominent: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(title)
                .font(.subheadline.weight(.medium))
                .foregroundStyle(prominent ? Theme.text : Theme.textSecondary)
                .lineLimit(1)
                .padding(.horizontal, Theme.Space.sm)
                .frame(minHeight: 32)
                .background(
                    RoundedRectangle(cornerRadius: Theme.Radius.row, style: .continuous)
                        .fill(prominent ? Theme.surfaceRaised : Color.clear)
                )
                // 32 pt chip, 44 pt touch area.
                .frame(minHeight: 44)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

/// The collapsible "Thinking" section above an answer.
struct ThinkingView: View {
    let message: ChatMessage
    @State private var expanded = false

    private var isThinking: Bool { message.pending && message.content.isEmpty }

    private var title: String {
        isThinking ? "Thinking…" : Format.thinkingTitle(for: message)
    }

    private var hint: String {
        expanded ? "Hides the thinking" : "Shows the thinking"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.xs) {
            Button {
                withAnimation(Theme.Motion.menu) {
                    expanded.toggle()
                }
            } label: {
                HStack(spacing: 6) {
                    ShimmerText(text: title, active: isThinking)
                        .font(.subheadline)
                        .foregroundStyle(Theme.textSecondary)
                    Image(systemName: "chevron.right")
                        .font(.caption.weight(Theme.iconWeight))
                        .foregroundStyle(Theme.textTertiary)
                        .rotationEffect(.degrees(expanded ? 90 : 0))
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(title)
            .accessibilityHint(hint)

            if expanded {
                Text(message.reasoning)
                    .font(.subheadline)
                    .foregroundStyle(Theme.textSecondary)
                    .lineSpacing(3)
                    .padding(.leading, Theme.Space.sm)
                    .overlay(alignment: .leading) {
                        Rectangle()
                            .fill(Theme.borderStrong)
                            .frame(width: 2)
                    }
                    .transition(.opacity)
            }
        }
    }
}
