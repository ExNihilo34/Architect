import AVFoundation
import Foundation
import Observation
import UIKit

/// State of the chat on screen: its messages, the draft, and the live reply stream.
@MainActor
@Observable
final class ChatController {
    /// Identifies this controller's screen, so scroll position and expanded sections reset when
    /// another chat opens (an object's address can be reused once it is freed).
    let viewID = UUID()
    private(set) var chatId: String? = nil
    var title = ""
    var starred = false
    private(set) var messages: [ChatMessage] = []
    private(set) var isLoading = false
    private(set) var loadError: String? = nil
    private(set) var isGenerating = false
    private(set) var isSending = false

    /// The project this chat belongs to ("" = none); for a chat not made yet, where it will be.
    private(set) var projectId = ""
    /// The chat's switches (web search). A chat that isn't made yet uses `draftWeb`.
    private(set) var tools = ChatTools()
    /// The chat's thinking level as the PC stores it ("" = Auto); for a new chat, the one chosen.
    private(set) var effort = ""
    /// Messages waiting to be sent when the reply finishes, oldest first (kept on the PC).
    private(set) var queue: [QueuedMessage] = []
    /// The web switch of a chat that isn't made yet (nil: the PC's "on in new chats" setting).
    private(set) var draftWeb: Bool? = nil
    /// "" for an ordinary chat; "project-chat" or "thread" for a project's own chats, where
    /// Architect works by itself (messages can't be edited or deleted there).
    private(set) var kind = ""

    /// The person's message of the latest turn (its id): the conversation keeps it at the top of
    /// the screen while its reply is written below it, and doesn't follow the reply's end
    /// (ConversationView). `turnCount` changes with every new turn; `turnStart` says where it
    /// started.
    private(set) var turnAnchor: String? = nil
    private(set) var turnCount = 0
    private(set) var turnStart = TurnStart.here

    enum TurnStart: Equatable {
        /// Sent from this screen (a message, Retry, an edit, a voice conversation): the screen goes to it.
        case here
        /// A waiting message went out by itself, or another device sent one: the screen goes to
        /// it only when it shows the end of the chat.
        case elsewhere
        /// The chat was opened while its reply is being written: shown at once.
        case opened
    }

    /// A message is being read aloud (its id), and the speaker that reads it.
    private(set) var readingId: String? = nil
    @ObservationIgnored private var reader: Speaker? = nil
    /// Learns about every change to the replies on screen (a voice conversation says them).
    @ObservationIgnored var onReply: ((ChatMessage, Bool) -> Void)? = nil

    var draft = ""
    var attachments: [ImageAttachment] = []

    @ObservationIgnored weak var app: AppModel?
    @ObservationIgnored private var streamTask: Task<Void, Never>? = nil
    @ObservationIgnored private var isDetached = false
    /// Text arrived on the current stream (so VoiceOver can be told when the reply is finished).
    @ObservationIgnored private var streamedText = false
    /// Counts the replies asked for from this screen. A chat that was fetched before the latest
    /// one was asked for is out of date and must not replace what is on screen.
    @ObservationIgnored private var replyCount = 0
    /// A fetched chat was set aside because a message was being sent: fetch it again afterwards.
    @ObservationIgnored private var reloadAfterSend = false

    /// The reply that is being written out letter by letter: the part of it that is on screen.
    /// nil when every message is shown in full.
    private(set) var typed: TypedReply? = nil
    @ObservationIgnored private var contentReveal = Reveal(text: "", now: 0)
    @ObservationIgnored private var reasoningReveal = Reveal(text: "", now: 0)
    @ObservationIgnored private var typingTask: Task<Void, Never>? = nil
    @ObservationIgnored private var lastTick = 0.0
    /// Stop was pressed: what arrives from now on is shown at once.
    @ObservationIgnored private var showAtOnce = false
    /// "Reply finished" is said when the reply is on screen in full.
    @ObservationIgnored private var announceWhenShown = false
    /// Where each tool step came in (message id -> step id -> gate): a step is shown once what
    /// arrived before it is on screen.
    @ObservationIgnored private var stepGates: [String: [String: StepGate]] = [:]
    /// What VoiceOver was last told about each step ("message/step" -> "status|words").
    @ObservationIgnored private var saidSteps: [String: String] = [:]
    /// A waiting message went out as the reply finished: load the chat again to follow its reply.
    @ObservationIgnored private var followNext = false
    /// The next load brings a turn that started away from send(): how the screen treats it.
    @ObservationIgnored private var turnOnLoad: TurnStart? = nil
    @ObservationIgnored private var loadWhenShown = false
    /// Loads of the chat on their way.
    @ObservationIgnored private var fetching = 0
    @ObservationIgnored private var linkCache: (key: String, allowed: Set<String>)? = nil

    init(chatId: String? = nil, projectId: String = "") {
        self.chatId = chatId
        self.projectId = projectId
        self.isLoading = chatId != nil
    }

    // MARK: Derived state

    /// A brand-new chat with nothing in it yet (shows the greeting).
    var isEmpty: Bool { chatId == nil && messages.isEmpty }

    var displayTitle: String {
        let trimmed = title.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? "New chat" : trimmed
    }

    /// Something is typed or picked in the message box.
    var hasDraft: Bool {
        !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !attachments.isEmpty
    }

    /// While a reply is being written, a message can wait in the chat's queue (PCs with "queue").
    var canQueue: Bool {
        isGenerating && chatId != nil && (app?.hasQueue ?? false)
    }

    var canSend: Bool {
        if isSending { return false }
        // While Architect controls the PC every change is refused (423): nothing is sent or queued.
        if app?.screenActive == true { return false }
        if isGenerating && !canQueue { return false }
        return hasDraft
    }

    /// The chat's web switch (or, for a chat not made yet, what it will start with).
    var webSwitch: Bool {
        guard let app, app.hasTools else { return false }
        if chatId == nil {
            return draftWeb ?? app.webSearchDefault
        }
        return tools.web
    }

    /// Web search really runs in this chat: its switch and the PC's master switch are on.
    var webOn: Bool {
        webSwitch && app?.webSearchMaster != false
    }

    /// The thinking level the picker shows (a level the model lacks is shown as the next one up).
    var shownEffort: String {
        Effort.shown(effort, offer: app?.effortOffer ?? Effort.offer(thinking: nil, effort: nil))
    }

    /// The `effort` field for send, queue and regenerate: only to a PC that lists "effort".
    private var effortField: String? {
        app?.hasEffort == true ? Effort.level(effort) : nil
    }

    /// The messages as they are on screen: of a reply that is being written out letter by letter,
    /// the part shown so far, and only the steps whose earlier text is on screen. It counts as
    /// still being written until all of it is there (so its sources, notices and actions wait).
    var visibleMessages: [ChatMessage] {
        guard let typed, let index = messages.lastIndex(where: { $0.id == typed.id }) else { return messages }
        var list = messages
        list[index].content = typed.content
        list[index].reasoning = typed.reasoning
        list[index].pending = true
        if let gates = stepGates[typed.id], !list[index].steps.isEmpty {
            list[index].steps = StepMerge.visibleSteps(
                list[index].steps, gates: gates,
                contentShown: typed.content.utf8.count, reasoningShown: typed.reasoning.utf8.count
            )
        }
        return list
    }

    /// Answer text has come after the last step on screen (the work row then stops saying
    /// "Thinking…"). `message` is the message as it is on screen.
    func answerFollowsSteps(_ message: ChatMessage) -> Bool {
        guard let last = message.steps.last, let gate = stepGates[message.id]?[last.id] else {
            return !message.content.isEmpty
        }
        return message.content.utf8.count > gate.content
    }

    /// The addresses a reply being written may link to (the live link rule), or nil when the rule
    /// doesn't apply to it.
    func allowedLinks(for message: ChatMessage) -> Set<String>? {
        guard message.pending, !message.isUser, LinkRule.applies(projectId: projectId, messages: messages) else { return nil }
        let sourceCount = messages.reduce(0) { $0 + $1.sources.count }
        let key = "\(messages.count)|\(sourceCount)|\(messages.last(where: { $0.isUser })?.id ?? "")"
        if let linkCache, linkCache.key == key {
            return linkCache.allowed
        }
        let allowed = LinkRule.allowed(messages: messages)
        linkCache = (key, allowed)
        return allowed
    }

    var lastAssistantId: String? {
        guard let last = messages.last, !last.isUser else { return nil }
        return last.id
    }

    // MARK: Loading

    /// Loads the chat from the PC; resumes the live stream if a reply is still being written.
    func load() async {
        guard let chatId, let api = app?.api else { return }
        fetching += 1
        defer { fetching -= 1 }
        if messages.isEmpty {
            isLoading = true
        }
        loadError = nil
        let repliesBefore = replyCount
        do {
            let chat = try await api.get(Chat.self, "/api/chats/\(chatId)")
            if isDetached { return }
            isLoading = false
            if isSending {
                // A message is being sent: the screen is newer than this answer.
                reloadAfterSend = true
                return
            }
            if replyCount != repliesBefore {
                // A reply was asked for while this was on its way: fetch the chat as it is now.
                await load()
                return
            }
            apply(chat)
            let inProgress = chat.generating || chat.messages.contains(where: { $0.pending })
            if inProgress {
                startStream()
            } else {
                // The PC says no reply is being written: stop listening for one.
                streamTask?.cancel()
                streamTask = nil
                isGenerating = false
            }
        } catch {
            if isDetached { return }
            isLoading = false
            loadError = app?.report(error, toast: !messages.isEmpty)
        }
    }

    private func apply(_ chat: Chat) {
        showAll()
        let shown = Set(messages.map(\.id))
        let opening = messages.isEmpty
        title = chat.title
        starred = chat.starred
        projectId = chat.projectId
        kind = chat.kind
        tools = chat.tools
        effort = chat.effort
        queue = chat.queue
        stepGates = [:]
        messages = chat.messages.filter { $0.role != "system" }
        isGenerating = chat.generating || messages.contains(where: { $0.pending })
        // A reply is being written to a message of the person's this screen didn't have yet: a
        // turn that started away from send() (or the chat was just opened while it's written).
        let asked = turnOnLoad
        turnOnLoad = nil
        if isGenerating, let last = messages.last(where: { $0.isUser }), !shown.contains(last.id) {
            startTurn(at: last.id, opening ? .opened : (asked ?? .elsewhere))
        } else if let anchor = turnAnchor, !messages.contains(where: { $0.id == anchor }) {
            turnAnchor = nil
        }
        onReplies()
    }

    /// A turn starts: its message goes to the top of the screen and its reply grows below it.
    private func startTurn(at messageId: String, _ start: TurnStart = .here) {
        turnAnchor = messageId
        turnStart = start
        turnCount += 1
    }

    /// The anchored message got the id the PC gave it.
    private func renameAnchor(_ old: String, to new: String) {
        if turnAnchor == old {
            turnAnchor = new
        }
    }

    /// Keeps the title, star and project in sync with the chat list.
    func syncSummary(from list: [ChatSummary]) {
        guard let chatId, let summary = list.first(where: { $0.id == chatId }) else { return }
        if title != summary.title && !summary.title.isEmpty {
            title = summary.title
        }
        if starred != summary.starred {
            starred = summary.starred
        }
        if projectId != summary.projectId {
            projectId = summary.projectId
        }
        if summary.generating && !isGenerating && !isSending && !isLoading && !loadPlanned {
            // A reply is being written that this screen doesn't follow: a waiting message went
            // out without a "done" naming it (after a screen run, or "Send now" on another
            // device). Load the chat to follow it, with its queue as it is now.
            resume()
        }
    }

    /// The chat is being loaded, or will be once the reply on screen is shown in full.
    private var loadPlanned: Bool { fetching > 0 || loadWhenShown }

    /// Screen control ended on the PC. Waiting messages it held back go out by themselves about a
    /// second later, and no "done" names them: load the chat then, to follow the reply.
    func screenRunEnded() {
        guard chatId != nil, !queue.isEmpty else { return }
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: 2_000_000_000)
            guard let self, !self.queue.isEmpty, !self.isGenerating, !self.isSending, !self.loadPlanned else { return }
            self.resume()
        }
    }

    /// The chat was moved into another project ("" = out of its project).
    func didMove(to projectId: String) {
        self.projectId = projectId
    }

    /// Called when the app returns to the foreground.
    func resume() {
        guard chatId != nil, !isDetached, !isSending else { return }
        Task { await load() }
    }

    /// The chat on screen was chosen again in the chat list: fetch it again, so a reply that
    /// arrived incomplete is put right. Not while a reply is being written (the stream is live).
    func reloadIfIdle() {
        guard !isGenerating, !isLoading else { return }
        resume()
    }

    /// Stops listening (the reply keeps being written on the PC).
    func detach() {
        isDetached = true
        loadWhenShown = false
        followNext = false
        onReply = nil
        stopReading()
        showAll()
        streamTask?.cancel()
        streamTask = nil
    }

    // MARK: Sending

    func send() async {
        guard canSend else { return }
        if isGenerating {
            // A reply is being written: the message waits in the chat's queue on the PC.
            await queueDraft()
            return
        }
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        let pickedImages = attachments
        let savedDraft = draft
        draft = ""
        attachments = []
        let sent = await deliver(text: text, images: pickedImages, spoken: false)
        if !sent && draft.isEmpty {
            draft = savedDraft
            attachments = pickedImages
        }
    }

    /// Something said in a voice conversation: sent as a message marked "spoken" (the PC asks for
    /// a short answer that sounds natural read aloud). `onAssistant` learns the id of its reply
    /// before the reply starts. Returns true when the message reached the PC.
    func sendSpoken(_ text: String, onAssistant: @escaping (String) -> Void) async -> Bool {
        guard !isSending, app?.screenActive != true else { return false }
        return await deliver(text: text, images: [], spoken: true, onAssistant: onAssistant)
    }

    /// Sends a message (making the chat first when there is none). Returns true when it reached the PC.
    private func deliver(text: String, images pickedImages: [ImageAttachment], spoken: Bool,
                         onAssistant: ((String) -> Void)? = nil) async -> Bool {
        guard let app, let api = app.api else { return false }
        let images = pickedImages.map { $0.dataURL }
        isSending = true
        Haptics.send()

        var local = ChatMessage.localUser(text: text, images: images)
        local.spoken = spoken
        messages.append(local)
        startTurn(at: local.id)

        var createdHere = false
        do {
            if chatId == nil {
                var request = NewChatRequest(title: "", systemPrompt: "")
                if app.hasProjects && !projectId.isEmpty {
                    request.projectId = projectId
                }
                if app.hasTools {
                    // Always to a PC with tools: it applies its "on in new chats" setting only
                    // when `tools` is there (`{}` when the switch wasn't touched), so apps from
                    // before 2.0 never get web search without knowing.
                    request.tools = ChatToolsPatch(web: draftWeb)
                }
                let created = try await api.send(Chat.self, "POST", "/api/chats", body: request)
                chatId = created.id
                title = created.title
                projectId = created.projectId
                tools = created.tools
                createdHere = true
                app.didCreateChat(created)
            }
            guard let chatId else { throw APIError.invalidResponse }
            let response = try await api.send(
                SendResponse.self, "POST", "/api/chats/\(chatId)/send",
                body: SendRequest(content: text, images: images, effort: effortField, spoken: spoken && app.hasTalk ? true : nil)
            )
            if let saved = response.message, let index = messages.firstIndex(where: { $0.id == local.id }) {
                messages[index] = saved
                renameAnchor(local.id, to: saved.id)
            }
            if !response.assistantId.isEmpty && !messages.contains(where: { $0.id == response.assistantId }) {
                messages.append(ChatMessage.pendingAssistant(id: response.assistantId, modelName: app.currentModelName))
            }
            onAssistant?(response.assistantId)
            replyCount += 1
            isSending = false
            startStream()
            Task { await app.refreshChats() }
        } catch {
            messages.removeAll { $0.id == local.id }
            if turnAnchor == local.id {
                turnAnchor = nil
            }
            if createdHere, let orphan = chatId {
                // The chat was made for this message only: go back to the greeting and remove
                // the empty chat, instead of leaving a blank screen and an empty "New chat".
                chatId = nil
                title = ""
                app.discardChat(orphan)
            }
            if chatId == nil, (error as? APIError) == APIError.server(status: 404, message: ProjectText.gone) {
                // The project was deleted (elsewhere): the next try makes the chat outside it.
                projectId = ""
            } else if chatId != nil, (error as? APIError)?.statusCode == 409 {
                // A reply is being written already (a waiting message went out by itself, or
                // another device sent one): follow it, so the box offers to queue this message.
                reloadAfterSend = true
            }
            isSending = false
            app.report(error)
            if reloadAfterSend {
                reloadAfterSend = false
                Task { await load() }
            }
            return false
        }
        if reloadAfterSend {
            reloadAfterSend = false
            Task { await load() }
        }
        return true
    }

    func stop() async {
        guard let chatId, let app, let api = app.api else { return }
        // What has arrived is shown right away, and so is what still arrives.
        showAtOnce = true
        showAll()
        do {
            try await api.call("POST", "/api/chats/\(chatId)/stop")
        } catch {
            showAtOnce = false
            app.report(error)
        }
    }

    /// Writes the last reply again. `force: "web_search"` makes its first step a web search
    /// ("Search the web for this"); `effort` is the thinking level for it ("Retry with Low
    /// thinking"), else the chat's own.
    /// `reply`: an older reply to write again (Architect 2.2): it and what came after it are kept as an
    /// earlier version. nil: the last reply.
    func retry(force: String? = nil, effort level: String? = nil, reply: ChatMessage? = nil) async {
        guard let chatId, let app, let api = app.api, !isGenerating, !isSending else { return }
        var body = RegenerateRequest()
        if let force, app.hasTools {
            body.force = force
        }
        if app.hasEffort {
            body.effort = level.map { Effort.level($0) } ?? Effort.level(effort)
        }
        // The replies at the end are written again as one; an older reply makes way with what came after it.
        var at = messages.count
        while at > 0 && !messages[at - 1].isUser {
            at -= 1
        }
        if let reply, let index = messages.firstIndex(where: { $0.id == reply.id }), index < at {
            at = index
            body.messageId = reply.id
        }
        isSending = true
        defer { isSending = false }
        do {
            let response = try await api.send(RegenerateResponse.self, "POST", "/api/chats/\(chatId)/regenerate", body: body)
            if app.hasEffort, let level, Effort.isLevel(level) {
                // The PC keeps the level as the chat's own from now on.
                effort = level == "auto" ? "" : level
            }
            showAll()
            let removed = Array(messages[min(at, messages.count)...])
            messages.removeSubrange(min(at, messages.count)...)
            if !response.assistantId.isEmpty {
                var placeholder = ChatMessage.pendingAssistant(id: response.assistantId, modelName: app.currentModelName)
                // The versions it will have (the PC says for sure as the reply starts).
                if let first = removed.first, removed.contains(where: { !$0.content.isEmpty }) {
                    let count = min(10, max(first.versionCount, 1) + 1)
                    placeholder.versionCount = count
                    placeholder.version = count - 1
                }
                messages.append(placeholder)
            }
            if let asked = messages.last(where: { $0.isUser }) {
                startTurn(at: asked.id)
            }
            replyCount += 1
            Haptics.send()
            isSending = false
            startStream()
        } catch {
            app.report(error)
        }
    }

    /// "Search the web for this": the last reply again, with a web search as its first step.
    func searchWeb() async {
        await retry(force: "web_search")
    }

    // MARK: Tools, thinking and the project

    /// Turns web search on or off for this chat (or the chat about to be made).
    func setWeb(_ on: Bool) async {
        guard let app else { return }
        guard let chatId else {
            draftWeb = on
            return
        }
        guard let api = app.api else { return }
        let previous = tools
        tools.web = on
        do {
            let updated = try await api.send(Chat.self, "PATCH", "/api/chats/\(chatId)", body: ChatPatch(tools: ChatToolsPatch(web: on)))
            if self.chatId == chatId {
                tools = updated.tools
            }
        } catch {
            if self.chatId == chatId {
                tools = previous
            }
            app.report(error)
        }
    }

    /// Chooses the thinking level of this chat (or of the chat about to be made).
    func setEffort(_ level: String) async {
        guard Effort.isLevel(level), let app else { return }
        let stored = level == "auto" ? "" : level
        guard let chatId else {
            effort = stored
            return
        }
        guard let api = app.api else { return }
        let previous = effort
        effort = stored
        Haptics.selection()
        do {
            let updated = try await api.send(Chat.self, "PATCH", "/api/chats/\(chatId)", body: ChatPatch(effort: level))
            if self.chatId == chatId {
                effort = updated.effort
            }
        } catch {
            if self.chatId == chatId {
                effort = previous
            }
            app.report(error)
        }
    }

    // MARK: Waiting messages (the queue)

    /// Puts the draft in the chat's queue on the PC while a reply is being written.
    private func queueDraft() async {
        guard let chatId, let app, let api = app.api else { return }
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        let pickedImages = attachments
        let images = pickedImages.map { $0.dataURL }
        let savedDraft = draft
        isSending = true
        draft = ""
        attachments = []
        Haptics.send()
        do {
            let response = try await api.send(
                QueueResponse.self, "POST", "/api/chats/\(chatId)/queue",
                body: SendRequest(content: text, images: images, effort: effortField)
            )
            isSending = false
            queue = response.queue
            if response.sent != nil {
                // The reply had just finished: the message went out at once.
                replyCount += 1
                reloadAfterSend = false
                turnOnLoad = .here
                await load()
                return
            }
            UIAccessibility.post(notification: .announcement, argument: QueueText.queued)
        } catch {
            isSending = false
            if draft.isEmpty {
                draft = savedDraft
                attachments = pickedImages
            }
            app.report(error)
        }
        if reloadAfterSend {
            reloadAfterSend = false
            Task { await load() }
        }
    }

    /// "Send now": the PC stops the reply (keeping what was written) and sends this message.
    func sendQueuedNow(_ item: QueuedMessage) async {
        guard let chatId, let app, let api = app.api else { return }
        if isGenerating {
            // What is still on its way of the stopped reply is shown at once.
            showAtOnce = true
            showAll()
        }
        do {
            _ = try await api.send(SendResponse.self, "POST", "/api/chats/\(chatId)/queue/\(item.id)/send", body: EmptyBody())
        } catch {
            showAtOnce = false
            app.report(error)
            if (error as? APIError)?.statusCode == 404 {
                await load()
            }
            return
        }
        queue.removeAll { $0.id == item.id }
        replyCount += 1
        Haptics.send()
        turnOnLoad = .here
        await load()
    }

    /// Changes the text of a waiting message. Returns true when the edit is over (saved, or the
    /// message isn't waiting any more).
    func editQueued(_ item: QueuedMessage, content: String) async -> Bool {
        guard let chatId, let app, let api = app.api else { return false }
        do {
            let response = try await api.send(
                QueueResponse.self, "PATCH", "/api/chats/\(chatId)/queue/\(item.id)",
                body: QueueEditRequest(content: content)
            )
            queue = response.queue
            return true
        } catch {
            app.report(error)
            if (error as? APIError)?.statusCode == 404 {
                await load()
                return true
            }
            return false
        }
    }

    func removeQueued(_ item: QueuedMessage) async {
        guard let chatId, let app, let api = app.api else { return }
        do {
            let response = try await api.send(QueueResponse.self, "DELETE", "/api/chats/\(chatId)/queue/\(item.id)", body: EmptyBody())
            queue = response.queue
        } catch {
            app.report(error)
        }
    }

    func copy(_ message: ChatMessage) {
        UIPasteboard.general.string = message.content
        app?.showToast(MessageRules.Words.copied, icon: "doc.on.doc")
    }

    // MARK: Message actions (Architect 2.2)

    /// What a message offers right now (nothing that changes the chat while a reply is written).
    func actions(for message: ChatMessage) -> MessageRules.Actions {
        guard app?.hasMessageActions == true else {
            // An older PC: copy, and Retry of the last reply, as before.
            var out = MessageRules.Actions()
            out.copy = !message.content.isEmpty && (!message.isUser || MessageRules.ownMessage(message))
            out.retry = !message.isUser && !message.pending && message.id == lastAssistantId
            return out
        }
        let live = isGenerating || isSending
        return MessageRules.actions(for: message, chatId: chatId, kind: kind, live: live, newest: message.id == lastAssistantId)
    }

    /// Your message with new words, sent again. The earlier version is kept (‹ 1/2 ›). Returns
    /// true when the PC took it.
    func edit(_ message: ChatMessage, to newText: String) async -> Bool {
        guard let chatId, let app, let api = app.api, !isGenerating, !isSending else { return false }
        let text = newText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty || !message.images.isEmpty else {
            app.showToast(MessageRules.Words.emptyEdit, icon: "exclamationmark.circle", isError: true)
            return false
        }
        guard let index = messages.firstIndex(where: { $0.id == message.id }) else { return true }
        let before = messages
        let count = min(10, max(message.versionCount, 1) + 1)
        var local = ChatMessage.localUser(text: text, images: message.images)
        local.versionCount = count
        local.version = count - 1
        showAll()
        messages.removeSubrange(index...)
        messages.append(local)
        messages.append(ChatMessage.pendingAssistant(id: "pending-" + UUID().uuidString, modelName: app.currentModelName))
        startTurn(at: local.id)
        isSending = true
        isGenerating = true
        Haptics.send()
        do {
            let response = try await api.send(
                SendResponse.self, "POST", "/api/chats/\(chatId)/messages/\(message.id)/edit",
                body: EditRequest(content: text, effort: effortField)
            )
            if let saved = response.message, let i = messages.firstIndex(where: { $0.id == local.id }) {
                messages[i] = saved
                renameAnchor(local.id, to: saved.id)
            }
            if !response.assistantId.isEmpty, let i = messages.lastIndex(where: { $0.pending && !$0.isUser }) {
                messages[i].id = response.assistantId
            }
            replyCount += 1
            isSending = false
            startStream()
            Task { await app.refreshChats() }
            return true
        } catch {
            messages = before
            isSending = false
            isGenerating = false
            app.report(error)
            if (error as? APIError)?.statusCode == 404 || (error as? APIError)?.statusCode == 409 {
                await load()
            }
            return false
        }
    }

    /// Deletes a message: one of yours goes with the reply after it; at a message with versions,
    /// only the version on screen goes (the one before it is shown).
    func delete(_ message: ChatMessage) async {
        guard let chatId, let app, let api = app.api, !isGenerating, !isSending else { return }
        let before = messages
        messages = MessageRules.without(message, in: messages)
        do {
            let chat = try await api.send(Chat.self, "DELETE", "/api/chats/\(chatId)/messages/\(message.id)", body: EmptyBody())
            if self.chatId == chatId {
                apply(chat)
            }
            app.showToast(MessageRules.Words.deleted, icon: "trash")
            Task { await app.refreshChats() }
        } catch {
            if self.chatId == chatId {
                messages = before
            }
            app.report(error)
            if (error as? APIError)?.statusCode == 404 {
                await load()
            }
        }
    }

    /// Shows another version of the chat from `message` on (`index` from 0).
    func showVersion(_ message: ChatMessage, _ index: Int) async {
        guard let chatId, let app, let api = app.api, !isGenerating, !isSending,
              let versions = MessageRules.versions(message), (0..<versions.count).contains(index), index != versions.index
        else { return }
        Haptics.selection()
        do {
            let chat = try await api.send(Chat.self, "POST", "/api/chats/\(chatId)/messages/\(message.id)/version", body: VersionRequest(version: index))
            if self.chatId == chatId {
                apply(chat)
                UIAccessibility.post(notification: .announcement, argument: MessageRules.Versions(count: versions.count, index: index).label)
            }
        } catch {
            app.report(error)
            if (error as? APIError)?.statusCode == 404 {
                await load()
            }
        }
    }

    /// Saves your thumbs up or down on a reply (value "" takes it back). Returns true when saved.
    @discardableResult
    func react(_ message: ChatMessage, value: String, reasons: [String] = [], note: String = "") async -> Bool {
        guard let chatId, let app, let api = app.api else { return false }
        let body = MessageRules.reactionBody(value: value, reasons: reasons, note: note)
        let previous = messages.first(where: { $0.id == message.id })?.reaction
        setReaction(message.id, body.value.map { Reaction(value: $0, reasons: body.reasons ?? [], note: body.note ?? "") })
        do {
            let answer = try await api.send(ReactionAnswer.self, "PUT", "/api/chats/\(chatId)/messages/\(message.id)/reaction", body: body)
            if self.chatId == chatId, let saved = answer.message {
                setReaction(message.id, saved.reaction)
            }
            return true
        } catch {
            if self.chatId == chatId {
                setReaction(message.id, previous)
            }
            app.report(error)
            return false
        }
    }

    private func setReaction(_ id: String, _ reaction: Reaction?) {
        if let index = messages.firstIndex(where: { $0.id == id }) {
            messages[index].reaction = reaction
        }
    }

    // MARK: Read aloud

    /// Reads a reply aloud in Architect's voice (tap again to stop).
    func readAloud(_ message: ChatMessage) {
        if readingId == message.id {
            stopReading()
            return
        }
        stopReading()
        guard let app, let api = app.api else { return }
        let list = TalkRules.sentences(message.content, done: true)
        guard !list.isEmpty else {
            app.showToast(TalkRules.Words.nothingToRead, icon: "speaker.slash")
            return
        }
        let session = AVAudioSession.sharedInstance()
        try? session.setCategory(.playback, mode: .spokenAudio)
        try? session.setActive(true)
        let speaker = Speaker(api: api)
        let id = message.id
        speaker.onState = { [weak self] state in
            guard let self, state == .idle, self.readingId == id else { return }
            self.stopReading()
        }
        speaker.onError = { [weak app] text, fatal in
            if fatal {
                app?.showToast(text, icon: "exclamationmark.circle", isError: true)
            }
        }
        reader = speaker
        readingId = id
        let language = TalkRules.scriptLanguage(message.content)
        for sentence in list {
            speaker.say(sentence, language: language)
        }
        speaker.end()
    }

    func stopReading() {
        let speaker = reader
        reader = nil
        readingId = nil
        speaker?.onState = nil
        speaker?.close()
        if speaker != nil {
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
    }

    /// Tells a voice conversation about the reply it waits for (every piece, and its end).
    private func onReplies() {
        guard let onReply, let last = messages.last, !last.isUser else { return }
        onReply(last, !last.pending)
    }

    // MARK: Streaming

    /// Follows GET /api/chats/{id}/stream until the reply is done. Reconnects with backoff after
    /// network trouble; the server resumes with a fresh snapshot.
    private func startStream() {
        guard let chatId, let api = app?.api, !isDetached else { return }
        streamTask?.cancel()
        isGenerating = true
        streamedText = false
        showAtOnce = false
        let path = "/api/chats/\(chatId)/stream"
        streamTask = Task { [weak self] in
            var attempt = 0
            while !Task.isCancelled {
                var finished = false
                do {
                    for try await payload in api.events(path) {
                        guard let self else { return }
                        guard let data = payload.data(using: .utf8),
                              let event = try? JSON.decode(StreamEvent.self, from: data) else { continue }
                        // Only an event the app understands counts as a working connection, so
                        // a stream that sends nothing usable is retried ever more slowly.
                        attempt = 0
                        if self.handle(event) {
                            finished = true
                            break
                        }
                    }
                } catch APIError.unauthorized {
                    self?.app?.handleUnauthorized()
                    return
                } catch let error as APIError where (400..<500).contains(error.statusCode ?? 0) {
                    // The PC refused (e.g. 404: the chat was deleted elsewhere). Trying again
                    // won't help, so stop here instead of retrying forever.
                    self?.streamRejected(error)
                    return
                } catch {
                    // Network trouble: reconnect below.
                }
                if Task.isCancelled { return }
                if finished {
                    self?.streamFinished()
                    return
                }
                attempt += 1
                let delay = min(8.0, 0.5 * pow(2.0, Double(min(attempt, 4))))
                try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
            }
        }
    }

    /// Applies one stream event. Returns true when nothing more will come for this reply.
    private func handle(_ event: StreamEvent) -> Bool {
        switch event.type {
        case "snapshot":
            queue = event.queue
            guard let message = event.message else { return false }
            // What the PC has so far is shown at once (its steps too); only what comes after it
            // is typed out.
            showAll()
            stepGates[message.id] = nil
            placeFromNewConnection(message)
            isGenerating = message.pending
            return !message.pending
        case "delta":
            let index = streamingIndex(for: event.messageId)
            beginTyping(messages[index])
            if !event.content.isEmpty {
                messages[index].content += event.content
                streamedText = true
                onReply?(messages[index], false) // (a voice conversation says each sentence as soon as it is complete)
            }
            if !event.reasoning.isEmpty {
                messages[index].reasoning += event.reasoning
            }
            isGenerating = true
            return false
        case "step":
            guard let step = event.step else { return false }
            let index = streamingIndex(for: event.messageId)
            let messageId = messages[index].id
            // A new step waits behind the text and thinking that arrived before it; a change to a
            // step that is there already shows at once.
            var gates = stepGates[messageId] ?? [:]
            if gates[step.id] == nil {
                gates[step.id] = StepGate(content: messages[index].content.utf8.count, reasoning: messages[index].reasoning.utf8.count)
                stepGates[messageId] = gates
            }
            messages[index].steps = StepMerge.merge(step, into: messages[index].steps)
            messages[index].sources = StepMerge.merge(sources: event.sources, into: messages[index].sources)
            messages[index].pending = true
            isGenerating = true
            announce(step, in: messageId)
            return false
        case "queue":
            queue = event.queue
            return false
        case "done":
            queue = event.queue
            if event.next != nil {
                followNext = true
            }
            if let message = event.message {
                settleTyping(for: message)
                upsert(message)
            } else {
                finishPending(id: event.messageId, error: "")
            }
            isGenerating = false
            onReplies()
            return true
        case "error":
            queue = event.queue
            if let message = event.message {
                settleTyping(for: message)
                upsert(message)
            } else {
                let text = event.error.isEmpty ? "Something went wrong while writing the reply." : event.error
                finishPending(id: event.messageId, error: text)
            }
            isGenerating = false
            onReplies()
            return true
        case "idle":
            // No reply is being written (any more). It ended before this connection was made:
            // right after it was asked for (no model chosen, llama.cpp stopped) or while the
            // phone was reconnecting. The event carries the PC's copy of the last reply, which
            // has the whole text, or the reason it failed.
            queue = event.queue
            showAll()
            if let message = event.message, !message.isUser {
                placeFromNewConnection(message)
            }
            finishPending(id: "", error: "")
            onReplies()
            return true
        default:
            return false
        }
    }

    /// The reply is complete (the final message came with the "done" event). Refresh the chat
    /// list so a title the PC just gave this chat shows up.
    private func streamFinished() {
        isGenerating = false
        streamTask = nil
        showAtOnce = false
        if typed == nil {
            announceFinishedReply()
        } else {
            announceWhenShown = true
        }
        if followNext {
            // A waiting message went out as this reply finished: follow its reply once this one
            // is on screen in full.
            followNext = false
            turnOnLoad = .elsewhere
            if typed == nil {
                Task { await load() }
            } else {
                loadWhenShown = true
            }
        }
        guard let app else { return }
        Task { await app.refreshChats() }
    }

    /// Says a step once when it starts and when it changes (never letter by letter).
    private func announce(_ step: ToolStep, in messageId: String) {
        let words = StepMerge.announcement(step)
        let key = "\(step.status)|\(words)"
        let slot = "\(messageId)/\(step.id)"
        if saidSteps[slot] == key { return }
        saidSteps[slot] = key
        if !words.isEmpty {
            UIAccessibility.post(notification: .announcement, argument: words)
        }
    }

    /// The stream was refused with a 4xx answer: end the reply with a plain explanation.
    private func streamRejected(_ error: APIError) {
        let text: String
        if error.statusCode == 404 {
            text = "This chat isn't on your PC anymore. It may have been deleted on another device."
        } else {
            text = error.errorDescription ?? "Something went wrong while writing the reply."
        }
        finishPending(id: "", error: text)
        streamTask = nil
    }

    /// Tells VoiceOver that the reply it was hearing about is complete (the web app uses a live
    /// region for the same thing). Silent when VoiceOver is off.
    private func announceFinishedReply() {
        guard streamedText, let last = messages.last, !last.isUser else { return }
        streamedText = false
        let note: String
        if last.wasStopped {
            note = "Reply stopped"
        } else if !last.error.isEmpty {
            note = "The reply couldn't be finished"
        } else {
            note = "Reply finished"
        }
        UIAccessibility.post(notification: .announcement, argument: note)
    }

    // MARK: Writing a reply out letter by letter

    private static var nowMs: Double { ProcessInfo.processInfo.systemUptime * 1000 }

    /// With "Reduce Motion" on, after Stop, or while the app isn't in front, text shows as it arrives.
    private var typesOut: Bool {
        !showAtOnce && !UIAccessibility.isReduceMotionEnabled && UIApplication.shared.applicationState == .active
    }

    /// Text is about to be added to `message`: from here on it is written out letter by letter.
    /// What it holds now is on screen already.
    private func beginTyping(_ message: ChatMessage) {
        if let typed, typed.id == message.id { return }
        showAll()
        guard typesOut else { return }
        let now = ChatController.nowMs
        contentReveal = Reveal(text: message.content, now: now)
        reasoningReveal = Reveal(text: message.reasoning, now: now)
        typed = TypedReply(id: message.id, content: message.content, reasoning: message.reasoning)
        lastTick = now
        typingTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 16_000_000)
                if Task.isCancelled { return }
                guard let self, self.typeOn() else { return }
            }
        }
    }

    /// One frame. Returns false when there is nothing left to write out.
    private func typeOn() -> Bool {
        guard let typed, let message = messages.last(where: { $0.id == typed.id }) else {
            showAll()
            return false
        }
        let now = ChatController.nowMs
        // A late frame (the app was away or busy) is not replayed.
        if now - lastTick > Typewriter.stallMs || !typesOut {
            showAll()
            return false
        }
        lastTick = now
        let ended = !message.pending
        contentReveal.step(message.content, now: now, ended: ended)
        // The thinking ends when the answer begins.
        reasoningReveal.step(message.reasoning, now: now, ended: ended || !message.content.isEmpty)
        if ended && contentReveal.isComplete(message.content) && reasoningReveal.isComplete(message.reasoning) {
            showAll()
            return false
        }
        let content = contentReveal.visible(message.content)
        let reasoning = reasoningReveal.visible(message.reasoning)
        if content.utf8.count != typed.content.utf8.count || reasoning.utf8.count != typed.reasoning.utf8.count {
            self.typed = TypedReply(id: typed.id, content: content, reasoning: reasoning)
        }
        return true
    }

    /// Everything that has arrived is on screen from now on.
    private func showAll() {
        typingTask?.cancel()
        typingTask = nil
        if typed != nil {
            typed = nil
        }
        if announceWhenShown {
            announceWhenShown = false
            announceFinishedReply()
        }
        if loadWhenShown {
            loadWhenShown = false
            Task { [weak self] in await self?.load() }
        }
    }

    /// The reply's final text is about to replace it. When that text is what is being written
    /// out plus more, the rest follows quickly; a reply that was stopped, or whose text differs,
    /// is shown at once.
    private func settleTyping(for final: ChatMessage) {
        guard let typed else { return }
        let follows = final.id == typed.id && !final.wasStopped
            && final.content.hasPrefix(typed.content) && final.reasoning.hasPrefix(typed.reasoning)
        if !follows {
            showAll()
        }
    }

    /// The reply a new connection starts with (snapshot, idle). When it is one this screen doesn't
    /// have while the reply it was following still waits here, that reply ended and a waiting
    /// message went out while the stream was reconnecting (the "done" was missed). Putting the new
    /// reply in the old one's place would lose the finished answer and the message that was sent,
    /// so it is added and the whole chat (messages and queue) is loaded again.
    private func placeFromNewConnection(_ message: ChatMessage) {
        guard StreamRules.missedReply(message, in: messages) else {
            upsert(message)
            return
        }
        messages.append(message)
        Task { [weak self] in await self?.load() }
    }

    private func upsert(_ message: ChatMessage) {
        if let index = messages.firstIndex(where: { $0.id == message.id }) {
            messages[index] = message
        } else if let index = messages.lastIndex(where: { $0.pending && !$0.isUser }), message.role == "assistant" {
            messages[index] = message
        } else {
            messages.append(message)
        }
    }

    /// The index of the message a delta belongs to (creating a placeholder if needed).
    private func streamingIndex(for id: String) -> Int {
        if !id.isEmpty, let index = messages.firstIndex(where: { $0.id == id }) {
            return index
        }
        if id.isEmpty, let index = messages.lastIndex(where: { $0.pending && !$0.isUser }) {
            return index
        }
        let placeholderID = id.isEmpty ? "pending-" + UUID().uuidString : id
        messages.append(ChatMessage.pendingAssistant(id: placeholderID, modelName: app?.currentModelName ?? ""))
        return messages.count - 1
    }

    private func finishPending(id: String, error: String) {
        for index in messages.indices where messages[index].pending {
            if id.isEmpty || messages[index].id == id {
                messages[index].pending = false
                if !error.isEmpty {
                    messages[index].error = error
                }
            }
        }
        isGenerating = false
    }
}

/// The part of a reply that is on screen while it is written out letter by letter.
struct TypedReply: Equatable {
    let id: String
    let content: String
    let reasoning: String
}

/// Pure rules of the reply stream (no UI, so ArchitectTests can check them).
enum StreamRules {
    /// The reply a new connection starts with (snapshot, idle) is not on screen, while another
    /// reply there still waits to be finished: the stream missed that reply's end (and the
    /// waiting message that went out with it), so the chat must be loaded again instead of the
    /// new reply taking the old one's place.
    static func missedReply(_ message: ChatMessage, in messages: [ChatMessage]) -> Bool {
        guard message.role == "assistant", !message.id.isEmpty,
              !messages.contains(where: { $0.id == message.id }) else { return false }
        return messages.contains { $0.pending && !$0.isUser }
    }
}
