import PhotosUI
import SwiftUI

/// The composer pinned to the bottom of the chat, plus the one-line note under it. Messages that
/// wait to be sent (the queue) sit above it.
struct ComposerBar: View {
    @Environment(AppModel.self) private var app
    let controller: ChatController
    var focus: FocusState<Bool>.Binding
    /// A voice conversation: while it runs, its panel takes the message box's place.
    let talk: TalkController

    var body: some View {
        VStack(spacing: Theme.Space.xs) {
            if app.hasQueue && !controller.queue.isEmpty && !talk.active {
                QueueRows(controller: controller)
                    .transition(.opacity)
            }
            if talk.active {
                TalkPanel(talk: talk)
                    .transition(.opacity)
            } else {
                ComposerBox(controller: controller, focus: focus, talk: talk)
                ComposerNote(controller: controller)
            }
        }
        .animation(Theme.Motion.menu, value: talk.active)
        .padding(.horizontal, Theme.Space.sm)
        .padding(.top, Theme.Space.xs)
        .padding(.bottom, Theme.Space.xs)
        .animation(Theme.Motion.menu, value: controller.queue.count)
        .frame(maxWidth: 768)
        .frame(maxWidth: .infinity)
        .background(
            LinearGradient(
                gradient: Gradient(stops: [
                    Gradient.Stop(color: Theme.bg.opacity(0), location: 0),
                    Gradient.Stop(color: Theme.bg, location: 0.28),
                ]),
                startPoint: .top,
                endPoint: .bottom
            )
            .ignoresSafeArea(edges: .bottom)
        )
    }
}

private struct ComposerBox: View {
    @Environment(AppModel.self) private var app
    @Bindable var controller: ChatController
    var focus: FocusState<Bool>.Binding
    let talk: TalkController
    @State private var pickerItems: [PhotosPickerItem] = []
    /// The "+" sheet (PCs with tools), and what opens once it has closed.
    @State private var showTools = false
    @State private var toolsFollowUp: ToolsFollowUp? = nil
    @State private var showPhotos = false
    /// Voice typing (Architect 2.2): what was typed before the microphone started, and the setup question.
    @State private var dictation = DictationController()
    @State private var draftBefore = ""
    @State private var showVoiceSetup = false
    /// Voice conversations: the downloads the setup question offers.
    @State private var talkParts: [TalkRules.Part] = []
    @State private var showTalkSetup = false

    private var placeholder: String {
        if controller.isEmpty && !controller.projectId.isEmpty && app.hasProjects {
            return ProjectText.placeholder
        }
        return "How can I help you today?"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if !controller.attachments.isEmpty {
                AttachmentStrip(controller: controller)
            }
            TextField(
                "Message",
                text: $controller.draft,
                prompt: Text(placeholder).foregroundColor(Theme.textTertiary),
                axis: .vertical
            )
            .font(.body)
            .foregroundStyle(Theme.text)
            .tint(Theme.accent)
            .lineLimit(1...8)
            .focused(focus)
            .disabled(dictation.isActive)
            .padding(.horizontal, 6)
            .accessibilityLabel("Message")

            if dictation.isActive {
                DictationBar(
                    dictation: dictation,
                    canSend: app.hasModel && !controller.isGenerating,
                    cancel: cancelDictation,
                    done: { finishDictation(andSend: false) },
                    send: { finishDictation(andSend: true) }
                )
            } else {
                buttonRow
            }
        }
        // The bottom row's buttons have 44 pt touch areas around 32 pt circles: these insets
        // line the "+" circle up with the text and leave the same 10 pt around the Send circle.
        .padding(.leading, 8)
        .padding(.trailing, 4)
        .padding(.top, 12)
        .padding(.bottom, 4)
        .background(
            RoundedRectangle(cornerRadius: Theme.Radius.composer, style: .continuous)
                .fill(Theme.surface)
        )
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.composer, style: .continuous)
                // `border` turns strong by itself under Increase Contrast (see Theme).
                .strokeBorder(focus.wrappedValue ? Theme.borderStrong : Theme.border, lineWidth: 1)
        )
        .shadow(color: Color.black.opacity(0.25), radius: 10, x: 0, y: 4)
        .animation(Theme.Motion.quick, value: focus.wrappedValue)
        .onChange(of: pickerItems) { _, items in
            loadImages(items)
        }
        .photosPicker(isPresented: $showPhotos, selection: $pickerItems, maxSelectionCount: 4, matching: .images)
        .sheet(isPresented: $showTools, onDismiss: afterTools) {
            ToolsSheet(controller: controller, followUp: $toolsFollowUp)
                .environment(app)
        }
        .onChange(of: dictation.spoken) { _, spoken in
            if dictation.isActive {
                controller.draft = VoiceText.compose(before: draftBefore, spoken: spoken)
            }
        }
        .alert(VoiceText.setupTitle, isPresented: $showVoiceSetup) {
            Button(VoiceText.setupConfirm) { setUpVoice() }
            Button("Not now", role: .cancel) {}
        } message: {
            Text(VoiceText.setupMessage(app.status?.voice?.downloadMB ?? 0))
        }
        .alert(TalkRules.Words.setupTitle, isPresented: $showTalkSetup) {
            Button(TalkRules.Words.setupConfirm) {
                let parts = talkParts
                Task { @MainActor in await app.installTalk(parts) }
            }
            Button("Not now", role: .cancel) {}
        } message: {
            Text(talkSetupMessage)
        }
        .onDisappear { dictation.cancel() }
    }

    /// The bottom row: "+", tools, model, microphone, queue and Send.
    private var buttonRow: some View {
        HStack(spacing: Theme.Space.xxs) {
            attachButton
            Spacer(minLength: Theme.Space.xs)
            // When the row is narrow, the model name is shortened first, never these.
            if controller.webOn {
                WebSearchPill(controller: controller)
                    .layoutPriority(1)
            }
            if app.hasEffort {
                EffortButton(controller: controller)
                    .layoutPriority(1)
            }
            ModelButton()
            if VoiceText.shown(features: app.status?.features ?? [], voice: app.status?.voice) {
                MicButton(voice: app.status?.voice, tap: micTapped)
                    .layoutPriority(1)
            }
            if controller.canQueue && controller.hasDraft {
                QueueButton(controller: controller)
                    .layoutPriority(1)
            }
            if talkOffered {
                // Like the Claude app: with nothing typed, the conversation button is in Send's place.
                TalkButton(tap: talkTapped)
                    .layoutPriority(1)
            } else {
                SendButton(controller: controller)
                    .layoutPriority(1)
            }
        }
    }

    // MARK: Voice conversations

    /// The sound-wave button shows: the PC has voice conversations, nothing is typed, and no reply is
    /// being written (Stop is there then).
    private var talkOffered: Bool {
        TalkRules.talkShown(features: app.features, voice: app.status?.voice, speech: app.status?.speech)
            && !controller.hasDraft && !controller.isGenerating && !controller.isSending
    }

    private func talkTapped() {
        let status = app.status
        switch TalkRules.talkAction(features: app.features, voice: status?.voice, speech: status?.speech) {
        case "talk":
            if !app.hasModel {
                app.showModelPicker = true
                return
            }
            if app.screenActive {
                app.showToast(ScreenBanner.composerLine, icon: "display")
                return
            }
            focus.wrappedValue = false
            Haptics.send()
            Task { @MainActor in await talk.start(app: app, chat: controller) }
        case "setup":
            talkParts = TalkRules.missingParts(voice: status?.voice, speech: status?.speech)
            showTalkSetup = true
        case "wait":
            app.showToast(TalkRules.Words.installing(TalkRules.installProgress(voice: status?.voice, speech: status?.speech)), icon: "arrow.down.circle")
        case "off":
            app.showToast(TalkRules.Words.off, icon: "waveform")
        default:
            let why = [status?.speech?.message ?? "", status?.voice?.message ?? ""].first { !$0.isEmpty } ?? TalkRules.Words.unavailable
            app.showToast(why, icon: "waveform", isError: true)
        }
    }

    /// "To talk with Architect, your PC downloads …" (after what went wrong last time, if it failed).
    private var talkSetupMessage: String {
        let status = app.status
        var failed: [String] = []
        if let voice = status?.voice, voice.state == "failed", !voice.message.isEmpty {
            failed.append(voice.message)
        }
        if let speech = status?.speech, speech.state == "failed", !speech.message.isEmpty {
            failed.append(speech.message)
        }
        let words = TalkRules.Words.setupMessage(TalkRules.partsText(talkParts))
        return failed.isEmpty ? words : failed.joined(separator: " ") + " " + words
    }

    // MARK: Voice typing

    private func micTapped() {
        let voice = app.status?.voice
        switch VoiceText.action(features: app.status?.features ?? [], voice: voice) {
        case "record":
            draftBefore = controller.draft
            focus.wrappedValue = false
            dictation.finishedEarly = { text in
                controller.draft = VoiceText.compose(before: draftBefore, spoken: text)
            }
            Task { @MainActor in
                await dictation.start(api: app.api) { message in
                    app.showToast(message, icon: "mic.slash", isError: true, seconds: 6)
                }
            }
        case "setup":
            showVoiceSetup = true
        case "wait":
            app.showToast(VoiceText.installing(voice?.progress ?? 0), icon: "arrow.down.circle")
        case "off":
            app.showToast(VoiceText.off, icon: "mic.slash")
        default:
            break
        }
    }

    private func setUpVoice() {
        Task { @MainActor in
            do {
                try await app.api?.call("POST", "/api/voice/install")
                app.showToast(VoiceText.installing(0), icon: "arrow.down.circle")
            } catch {
                app.showToast(error.localizedDescription, icon: "exclamationmark.triangle", isError: true)
            }
        }
    }

    private func cancelDictation() {
        dictation.cancel()
        controller.draft = draftBefore
    }

    private func finishDictation(andSend: Bool) {
        Task { @MainActor in
            let spoken = await dictation.finish()
            controller.draft = VoiceText.compose(before: draftBefore, spoken: spoken)
            if andSend && controller.canSend && app.hasModel {
                await controller.send()
            }
        }
    }

    /// The tools sheet has closed: open what was chosen in it.
    private func afterTools() {
        let next = toolsFollowUp
        toolsFollowUp = nil
        if next == .pictures {
            showPhotos = true
        } else if next == .models {
            app.showModelPicker = true
        }
    }

    @ViewBuilder
    private var attachButton: some View {
        if app.hasTools {
            // Pictures and the web search switch (design 1.1, "The tools menu").
            Button {
                showTools = true
            } label: {
                Image(systemName: "plus")
            }
            .buttonStyle(IconButtonStyle())
            .accessibilityLabel("Add pictures and tools")
        } else if app.visionAvailable {
            PhotosPicker(selection: $pickerItems, maxSelectionCount: 4, matching: .images) {
                Image(systemName: "plus")
            }
            .buttonStyle(IconButtonStyle())
            .disabled(controller.attachments.count >= 8)
            .accessibilityLabel("Add photos")
        } else {
            Button {
                app.showToast("This model can't see images. Choose a model with vision to add photos.", icon: "photo")
            } label: {
                Image(systemName: "plus")
                    .opacity(0.5)
            }
            .buttonStyle(IconButtonStyle())
            .accessibilityLabel("Add photos")
            .accessibilityHint("Not available with this model")
        }
    }

    private func loadImages(_ items: [PhotosPickerItem]) {
        guard !items.isEmpty else { return }
        pickerItems = []
        let target = controller
        Task { @MainActor in
            for item in items {
                if target.attachments.count >= 8 { break }
                guard let data = try? await item.loadTransferable(type: Data.self) else { continue }
                let encoded = await Task.detached(priority: .userInitiated) {
                    ImageEncoder.encode(data)
                }.value
                if let encoded {
                    target.attachments.append(ImageEncoder.attachment(from: encoded))
                }
            }
        }
    }
}

/// Picked photos as 56 pt rounded thumbnails, each with a remove button.
private struct AttachmentStrip: View {
    let controller: ChatController

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: Theme.Space.xs) {
                ForEach(controller.attachments) { attachment in
                    thumbnail(attachment)
                }
            }
            .padding(.top, 6)
            .padding(.trailing, 6)
        }
    }

    private func thumbnail(_ attachment: ImageAttachment) -> some View {
        Image(uiImage: attachment.thumbnail)
            .resizable()
            .scaledToFill()
            .frame(width: 56, height: 56)
            .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                    .strokeBorder(Theme.border, lineWidth: 1)
            )
            .overlay(alignment: .topTrailing) {
                Button {
                    controller.attachments.removeAll { $0.id == attachment.id }
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 10, weight: Theme.iconWeight))
                        .foregroundStyle(Theme.text)
                        .frame(width: 20, height: 20)
                        .background(Circle().fill(Theme.surfaceRaised))
                        .overlay(Circle().strokeBorder(Theme.borderStrong, lineWidth: 1))
                        // A 44 pt touch area around the small badge.
                        .padding(12)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                // The padding moved the badge 12 pt inwards; this keeps it on the corner.
                .offset(x: 18, y: -18)
                .accessibilityLabel("Remove photo")
            }
    }
}

/// The model picker button inside the composer (ghost style).
private struct ModelButton: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        Button {
            app.showModelPicker = true
        } label: {
            HStack(spacing: 4) {
                Text(label)
                    .font(.footnote.weight(.medium))
                    .lineLimit(1)
                    .truncationMode(.tail)
                if app.isModelLoading, let status = app.status {
                    Text(Format.percent(status.model.progress))
                        .font(Theme.Typeface.meta)
                        .monospacedDigit()
                        .foregroundStyle(Theme.warning)
                }
                Image(systemName: "chevron.down")
                    .font(.caption2.weight(Theme.iconWeight))
            }
            .foregroundStyle(Theme.textSecondary)
            .padding(.horizontal, Theme.Space.xs)
            .frame(maxWidth: 190, minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Model: \(label)")
        .accessibilityHint("Choose a model")
    }

    private var label: String {
        let name = app.currentModelName
        return name.isEmpty ? "Choose model" : name
    }
}

/// Send (accent circle) or Stop (light circle with a dark square) while a reply is being written.
private struct SendButton: View {
    @Environment(AppModel.self) private var app
    let controller: ChatController

    var body: some View {
        if controller.isGenerating {
            Button {
                Task { @MainActor in await controller.stop() }
            } label: {
                ZStack {
                    Circle().fill(Theme.text)
                    RoundedRectangle(cornerRadius: 2, style: .continuous)
                        .fill(Theme.bg)
                        .frame(width: 10, height: 10)
                }
                .frame(width: 32, height: 32)
                .frame(width: 44, height: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Stop")
        } else {
            Button {
                Task { @MainActor in await controller.send() }
            } label: {
                ZStack {
                    Circle().fill(isEnabled ? Theme.accent : Theme.active)
                    Image(systemName: "arrow.up")
                        .font(.system(size: 15, weight: Theme.iconWeight))
                        .foregroundStyle(isEnabled ? Theme.onAccent : Theme.textTertiary)
                }
                .frame(width: 32, height: 32)
                .frame(width: 44, height: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(!isEnabled)
            .animation(Theme.Motion.quick, value: isEnabled)
            .accessibilityLabel("Send")
        }
    }

    private var isEnabled: Bool {
        controller.canSend && app.hasModel
    }
}

/// The quiet line under the composer: model loading progress, a hint, or the privacy note.
private struct ComposerNote: View {
    @Environment(AppModel.self) private var app
    let controller: ChatController

    var body: some View {
        Group {
            if app.screenActive {
                // Every change is refused while Architect controls the PC (423).
                Text(ScreenBanner.composerLine)
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)
                    .multilineTextAlignment(.center)
                    .fixedSize(horizontal: false, vertical: true)
            } else if app.isModelLoading, let status = app.status {
                VStack(spacing: 6) {
                    Text("Loading \(status.model.displayName) · \(Format.percent(status.model.progress))")
                        .font(.caption)
                        .monospacedDigit()
                        .foregroundStyle(Theme.textTertiary)
                        .lineLimit(1)
                    ProgressLine(value: status.model.progress, color: Theme.warning)
                        .frame(maxWidth: 220)
                }
            } else if !app.hasModel {
                Button {
                    app.showModelPicker = true
                } label: {
                    Text("Choose a model to start chatting.")
                        .font(.caption)
                        .foregroundStyle(Theme.textSecondary)
                        .underline()
                }
                .buttonStyle(.plain)
            } else if controller.isEmpty {
                if controller.webOn {
                    Label {
                        Text("Runs on your PC. Web search is on: search words go to the internet.")
                    } icon: {
                        Image(systemName: "globe")
                    }
                    .font(.caption)
                    .foregroundStyle(Theme.textTertiary)
                    .multilineTextAlignment(.center)
                } else {
                    Text("Runs privately on your PC.")
                        .font(.caption)
                        .foregroundStyle(Theme.textTertiary)
                }
            }
        }
        .frame(maxWidth: .infinity)
        .animation(Theme.Motion.menu, value: app.isModelLoading)
    }
}
