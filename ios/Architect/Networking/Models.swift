import Foundation

// JSON shapes from architect/schema.py (camelCase keys). Every decoder is tolerant: unknown keys are
// ignored and missing or malformed values fall back to defaults, so a newer or older server never
// crashes the app.

// MARK: - Status (GET /api/status, event "status" on GET /api/events)

struct AppInfo: Decodable, Equatable {
    var name = "Architect"
    var version = ""
    var os = ""

    init() {}

    enum CodingKeys: String, CodingKey { case name, version, os }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        name = c.value(.name, default: "Architect")
        version = c.value(.version, default: "")
        os = c.value(.os, default: "")
    }
}

struct EngineStatus: Decodable, Equatable {
    var state = ""
    var version = ""
    var backend = ""
    var progress: Double = 0
    var message = ""
    var updateAvailable = ""

    init() {}

    enum CodingKeys: String, CodingKey { case state, version, backend, progress, message, updateAvailable }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        state = c.value(.state, default: "")
        version = c.value(.version, default: "")
        backend = c.value(.backend, default: "")
        progress = c.value(.progress, default: 0)
        message = c.value(.message, default: "")
        updateAvailable = c.value(.updateAvailable, default: "")
    }
}

struct ServerProcessStatus: Decodable, Equatable {
    var state = ""
    var message = ""

    init() {}

    enum CodingKeys: String, CodingKey { case state, message }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        state = c.value(.state, default: "")
        message = c.value(.message, default: "")
    }
}

struct CurrentModel: Decodable, Equatable {
    var id = ""
    var name = ""
    var state = ""
    var progress: Double = 0
    var message = ""
    var vision = false
    /// Can use tools; nil = not known yet (the PC decides when a message is sent).
    var tools: Bool?
    /// The real context size of the loaded model (Architect 2.0).
    var contextSize: Int?
    /// Can think before it answers; nil = not known (every thinking level is offered).
    var thinking: Bool?
    /// The thinking levels offered besides "auto"; nil = not known (every level).
    var effort: [String]?

    init() {}

    enum CodingKeys: String, CodingKey { case id, name, state, progress, message, vision, tools, contextSize, thinking, effort }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.value(.id, default: "")
        name = c.value(.name, default: "")
        state = c.value(.state, default: "")
        progress = c.value(.progress, default: 0)
        message = c.value(.message, default: "")
        vision = c.value(.vision, default: false)
        tools = c.maybe(.tools)
        contextSize = c.maybe(.contextSize)
        thinking = c.maybe(.thinking)
        effort = c.optionalList(.effort)
    }

    var displayName: String { name.isEmpty ? id : name }
}

struct DownloadStatus: Decodable, Equatable, Identifiable {
    var id = ""
    var name = ""
    var done: Int64 = 0
    var total: Int64 = 0
    var state = ""
    var error = ""

    enum CodingKeys: String, CodingKey { case id, name, done, total, state, error }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.value(.id, default: "")
        name = c.value(.name, default: "")
        done = c.value(.done, default: Int64(0))
        total = c.value(.total, default: Int64(0))
        state = c.value(.state, default: "")
        error = c.value(.error, default: "")
    }
}

struct RemoteStatus: Decodable, Equatable {
    var mode = ""
    var state = ""
    var url = ""
    var message = ""
    var actionUrl = ""

    init() {}

    enum CodingKeys: String, CodingKey { case mode, state, url, message, actionUrl }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        mode = c.value(.mode, default: "")
        state = c.value(.state, default: "")
        url = c.value(.url, default: "")
        message = c.value(.message, default: "")
        actionUrl = c.value(.actionUrl, default: "")
    }
}

struct HardwareSummary: Decodable, Equatable {
    var text = ""

    init() {}

    enum CodingKeys: String, CodingKey { case text }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        text = c.value(.text, default: "")
    }
}

/// Architect's own updates on the PC (Architect 2.1.1). Installing restarts Architect, so the iPhone only
/// says what is coming; the PC installs it (by itself when it isn't busy, or when asked there).
struct AppUpdateStatus: Decodable, Equatable {
    var state = ""
    var current = ""
    var latest = ""
    var progress: Double = 0
    var mode = ""
    var canInstall = false
    var skipped = false
    var message = ""

    init() {}

    enum CodingKeys: String, CodingKey { case state, current, latest, progress, mode, canInstall, skipped, message }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        state = c.value(.state, default: "")
        current = c.value(.current, default: "")
        latest = c.value(.latest, default: "")
        progress = c.value(.progress, default: 0)
        mode = c.value(.mode, default: "")
        canInstall = c.value(.canInstall, default: false)
        skipped = c.value(.skipped, default: false)
        message = c.value(.message, default: "")
    }

    /// One plain sentence for Settings → About, or "" when there is nothing to say.
    var summary: String {
        switch state {
        case "downloading": return "Downloading Architect \(latest)…"
        case "installing": return "Installing Architect \(latest). Architect restarts on your PC in a moment."
        case "available", "ready":
            if latest.isEmpty { return "" }
            if mode == "auto" && canInstall && !skipped {
                return "Architect \(latest) is out. Your PC installs it by itself when Architect isn’t busy."
            }
            return "Architect \(latest) is out. Install it on your PC: Settings → About."
        default: return ""
        }
    }
}

struct ArchitectStatus: Decodable, Equatable {
    var app = AppInfo()
    var engine = EngineStatus()
    var server = ServerProcessStatus()
    var model = CurrentModel()
    var downloads: [DownloadStatus] = []
    var remote = RemoteStatus()
    var hardware = HardwareSummary()
    var firstRun = false
    /// What this PC's Architect can do ("tools", "projects", "screen", "effort", "queue"). Empty on an
    /// Architect 1.0.x PC: the app then looks and works as before. Never compare version numbers.
    var features: [String] = []
    /// Screen control (absent on a PC without it).
    var screen: ScreenStatus?
    /// Voice typing (Architect 2.2; absent on older PCs).
    var voice: VoiceStatus?
    /// Architect's voice, for voice conversations and "Read aloud" (Architect 2.2; absent on older PCs).
    var speech: SpeechStatus?
    /// Architect's own updates (absent before Architect 2.1.1).
    var appUpdate: AppUpdateStatus?

    init() {}

    enum CodingKeys: String, CodingKey { case app, engine, server, model, downloads, remote, hardware, firstRun, features, screen, voice, speech, appUpdate }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        app = c.value(.app, default: AppInfo())
        engine = c.value(.engine, default: EngineStatus())
        server = c.value(.server, default: ServerProcessStatus())
        model = c.value(.model, default: CurrentModel())
        downloads = c.value(.downloads, default: [DownloadStatus]())
        remote = c.value(.remote, default: RemoteStatus())
        hardware = c.value(.hardware, default: HardwareSummary())
        firstRun = c.value(.firstRun, default: false)
        features = c.list(.features)
        screen = c.maybe(.screen)
        voice = c.maybe(.voice)
        speech = c.maybe(.speech)
        appUpdate = c.maybe(.appUpdate)
    }
}

// MARK: - Models (GET /api/models)

struct AIModel: Decodable, Equatable, Identifiable {
    var id = ""
    var name = ""
    var quant = ""
    var params = ""
    var arch = ""
    var sizeBytes: Int64 = 0
    var contextMax = 0
    var vision = false
    var source = ""
    var state = ""
    var progress: Double = 0
    var current = false
    var fit = ""
    var fitText = ""
    var usable = true
    var problem = ""
    /// Can use tools, as seen the last time it was loaded; nil = never loaded.
    var tools: Bool?
    /// Can think before it answers, as seen the last time it was loaded; nil = not known.
    var thinking: Bool?

    enum CodingKeys: String, CodingKey {
        case id, name, quant, params, arch, sizeBytes, contextMax, vision, source, state, progress
        case current, fit, fitText, usable, problem, tools, thinking
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.value(.id, default: "")
        name = c.value(.name, default: "")
        quant = c.value(.quant, default: "")
        params = c.value(.params, default: "")
        arch = c.value(.arch, default: "")
        sizeBytes = c.value(.sizeBytes, default: Int64(0))
        contextMax = c.value(.contextMax, default: 0)
        vision = c.value(.vision, default: false)
        source = c.value(.source, default: "")
        state = c.value(.state, default: "")
        progress = c.value(.progress, default: 0)
        current = c.value(.current, default: false)
        fit = c.value(.fit, default: "")
        fitText = c.value(.fitText, default: "")
        usable = c.value(.usable, default: true)
        problem = c.value(.problem, default: "")
        tools = c.maybe(.tools)
        thinking = c.maybe(.thinking)
    }

    var displayName: String { name.isEmpty ? id : name }
}

struct ModelsResponse: Decodable {
    var current = ""
    var models: [AIModel] = []

    enum CodingKeys: String, CodingKey { case current, models }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        current = c.value(.current, default: "")
        models = c.value(.models, default: [AIModel]())
    }
}

// MARK: - Chats

struct MessageStats: Decodable, Equatable {
    var promptTokens: Int?
    var completionTokens: Int?
    var tokensPerSecond: Double?
    var durationMs: Int?
    var thinkingMs: Int?
    /// Model calls in this reply (absent or 1 = a plain reply).
    var steps: Int?

    enum CodingKeys: String, CodingKey { case promptTokens, completionTokens, tokensPerSecond, durationMs, thinkingMs, steps }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        promptTokens = c.maybe(.promptTokens)
        completionTokens = c.maybe(.completionTokens)
        tokensPerSecond = c.maybe(.tokensPerSecond)
        durationMs = c.maybe(.durationMs)
        thinkingMs = c.maybe(.thinkingMs)
        steps = c.maybe(.steps)
    }
}

struct ChatMessage: Decodable, Equatable, Identifiable {
    var id = ""
    var role = "assistant"
    var content = ""
    var images: [String] = []
    var reasoning = ""
    var modelId = ""
    var modelName = ""
    var createdAt: Date?
    var stats: MessageStats?
    var pending = false
    var error = ""
    /// The reply was cut off because the model's context filled up while it was written.
    var truncated = false
    /// What the tools did in this reply, in order (Architect 2.0).
    var steps: [ToolStep] = []
    /// What the reply could cite, numbered from 1.
    var sources: [Source] = []
    /// Quiet lines under the reply.
    var notices: [String] = []
    /// The PC's one-line summary of the work ("Thought for 9 s · Searched the web").
    var stepsSummary = ""
    /// The thinking level the reply was written with ("" = Auto).
    var effort = ""
    /// Set on a reply that thought until it ran out of room: the level its Retry offers.
    var retryEffort = ""
    /// Who sent a user message: "" or "pc" or a device id for the person; "architect:task",
    /// "architect:go-on", "architect:report", "architect:note" for what Architect sent itself (Architect 2.1).
    var via = ""
    /// Where the chat has other versions (an edited message, a reply written again; Architect 2.2):
    /// how many there are (0: none) and which one is shown, from 0.
    var versionCount = 0
    var version = 0
    /// Your thumbs up or down on a reply, which Architect learns from (Architect 2.2).
    var reaction: Reaction?
    /// Said in a voice conversation (Architect 2.2): the PC asks for a short answer that sounds natural read aloud.
    var spoken = false

    init() {}

    enum CodingKeys: String, CodingKey {
        case id, role, content, images, reasoning, modelId, modelName, createdAt, stats, pending, error, truncated
        case steps, sources, notices, stepsSummary, effort, retryEffort, via, versionCount, version, reaction, spoken
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.value(.id, default: "")
        role = c.value(.role, default: "assistant")
        content = c.value(.content, default: "")
        images = c.value(.images, default: [String]())
        reasoning = c.value(.reasoning, default: "")
        modelId = c.value(.modelId, default: "")
        modelName = c.value(.modelName, default: "")
        createdAt = c.date(.createdAt)
        stats = c.maybe(.stats)
        pending = c.value(.pending, default: false)
        error = c.value(.error, default: "")
        truncated = c.value(.truncated, default: false)
        steps = c.list(.steps)
        sources = c.list(.sources)
        notices = Array((c.list(.notices) as [String]).filter { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }.prefix(5))
        stepsSummary = c.value(.stepsSummary, default: "")
        effort = c.value(.effort, default: "")
        retryEffort = c.value(.retryEffort, default: "")
        via = c.value(.via, default: "")
        versionCount = max(0, c.value(.versionCount, default: 0))
        // (The newest when the number is missing.)
        version = max(0, c.value(.version, default: versionCount - 1))
        reaction = c.maybe(.reaction)
        spoken = c.value(.spoken, default: false)
    }

    var isUser: Bool { role == "user" }

    /// A message Architect sent itself in a project chat or a thread (the task, "go on", a report).
    var isFromArchitect: Bool { isUser && via.hasPrefix("architect") }

    /// The label above such a message.
    var architectLabel: String {
        switch via {
        case "architect:task": return "Task"
        case "architect:report": return "Report from a thread"
        case "architect:go-on": return "Architect asked it to go on"
        default: return "Note from Architect"
        }
    }

    /// The quiet "stopped by you" state, shown as tertiary text instead of an error.
    var wasStopped: Bool { error.trimmingCharacters(in: .whitespaces).lowercased() == "stopped" }

    static func localUser(text: String, images: [String]) -> ChatMessage {
        var message = ChatMessage()
        message.id = "local-" + UUID().uuidString
        message.role = "user"
        message.content = text
        message.images = images
        message.createdAt = Date()
        return message
    }

    static func pendingAssistant(id: String, modelName: String) -> ChatMessage {
        var message = ChatMessage()
        message.id = id
        message.role = "assistant"
        message.modelName = modelName
        message.pending = true
        message.createdAt = Date()
        return message
    }
}

/// A thumbs up or down on a reply (Architect 2.2): "up" or "down", what was wrong (a thumbs down
/// only, words from `MessageRules.reasons`) and a note.
struct Reaction: Decodable, Equatable {
    var value = ""
    var reasons: [String] = []
    var note = ""

    init(value: String = "", reasons: [String] = [], note: String = "") {
        self.value = value
        self.reasons = reasons
        self.note = note
    }

    enum CodingKeys: String, CodingKey { case value, reasons, note }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        value = c.value(.value, default: "")
        reasons = c.list(.reasons)
        note = c.value(.note, default: "")
    }
}

struct Chat: Decodable, Equatable, Identifiable {
    var id = ""
    var title = ""
    var systemPrompt = ""
    var createdAt: Date?
    var updatedAt: Date?
    var messages: [ChatMessage] = []
    var generating = false
    var starred = false
    /// The project this chat belongs to ("" = none).
    var projectId = ""
    /// The chat's switches (absent = web search off).
    var tools = ChatTools()
    /// The chat's thinking level ("" = Auto).
    var effort = ""
    /// Messages waiting to be sent after the reply, oldest first.
    var queue: [QueuedMessage] = []
    /// "" for an ordinary chat; "project-chat" or "thread" for a project's own chats (Architect 2.1).
    var kind = ""
    /// A thread's state ("" when the chat is not a thread).
    var threadState = ""

    enum CodingKeys: String, CodingKey {
        case id, title, systemPrompt, createdAt, updatedAt, messages, generating, starred
        case projectId, tools, effort, queue, kind, thread
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.value(.id, default: "")
        title = c.value(.title, default: "")
        systemPrompt = c.value(.systemPrompt, default: "")
        createdAt = c.date(.createdAt)
        updatedAt = c.date(.updatedAt)
        messages = c.value(.messages, default: [ChatMessage]())
        generating = c.value(.generating, default: false)
        starred = c.value(.starred, default: false)
        projectId = c.value(.projectId, default: "")
        tools = c.value(.tools, default: ChatTools())
        effort = c.value(.effort, default: "")
        queue = c.list(.queue)
        kind = c.value(.kind, default: "")
        let info: ThreadRecord? = c.maybe(.thread)
        threadState = info?.state ?? ""
    }
}

/// The part of a thread's record this app shows: its state (queued, working, waiting, review,
/// done, failed, stopped).
struct ThreadRecord: Decodable, Equatable, Hashable {
    var state = ""

    enum CodingKeys: String, CodingKey { case state }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        state = c.value(.state, default: "")
    }

    /// The words for a state, as the PC's page says them.
    static func label(_ state: String) -> String {
        switch state {
        case "queued": return "Waiting its turn"
        case "working": return "Working"
        case "waiting": return "Needs your answer"
        case "review": return "Ready to look at"
        case "done": return "Done"
        case "failed": return "Failed"
        case "stopped": return "Stopped"
        default: return ""
        }
    }
}

struct ChatSummary: Decodable, Equatable, Identifiable, Hashable {
    var id = ""
    var title = ""
    var updatedAt: Date?
    var preview = ""
    var generating = false
    var messages = 0
    var starred = false
    /// The project this chat belongs to ("" = none).
    var projectId = ""
    /// "" for an ordinary chat; "project-chat" or "thread" for a project's own chats (Architect 2.1).
    var kind = ""
    /// A thread's state ("" when the chat is not a thread).
    var threadState = ""

    init(id: String, title: String, updatedAt: Date?, preview: String, generating: Bool, messages: Int, starred: Bool, projectId: String = "", kind: String = "", threadState: String = "") {
        self.id = id
        self.title = title
        self.updatedAt = updatedAt
        self.preview = preview
        self.generating = generating
        self.messages = messages
        self.starred = starred
        self.projectId = projectId
        self.kind = kind
        self.threadState = threadState
    }

    /// An ordinary chat of the person (not a project's own chat or a thread).
    var isPlain: Bool { kind.isEmpty }

    init(chat: Chat) {
        self.init(
            id: chat.id,
            title: chat.title,
            updatedAt: chat.updatedAt ?? Date(),
            preview: "",
            generating: chat.generating,
            messages: chat.messages.count,
            starred: chat.starred,
            projectId: chat.projectId,
            kind: chat.kind,
            threadState: chat.threadState
        )
    }

    enum CodingKeys: String, CodingKey { case id, title, updatedAt, preview, generating, messages, starred, projectId, kind, thread }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.value(.id, default: "")
        title = c.value(.title, default: "")
        updatedAt = c.date(.updatedAt)
        preview = c.value(.preview, default: "")
        generating = c.value(.generating, default: false)
        messages = c.value(.messages, default: 0)
        starred = c.value(.starred, default: false)
        projectId = c.value(.projectId, default: "")
        kind = c.value(.kind, default: "")
        let info: ThreadRecord? = c.maybe(.thread)
        threadState = info?.state ?? ""
    }

    var displayTitle: String {
        let trimmed = title.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? "New chat" : trimmed
    }
}

/// One event of GET /api/chats/{id}/stream. type: snapshot | delta | step | queue | done | error | idle.
struct StreamEvent: Decodable {
    var type = ""
    var messageId = ""
    var content = ""
    var reasoning = ""
    var message: ChatMessage?
    var error = ""
    /// "step": the whole step (insert it, or replace the one with the same id). nil when it
    /// couldn't be read (no id): the event is then ignored.
    var step: ToolStep?
    /// "step": new or changed sources of the reply.
    var sources: [Source] = []
    /// "queue", and snapshot / idle / done / error: the chat's waiting messages (absent = none).
    var queue: [QueuedMessage] = []
    /// "done": the waiting message that went out next (follow its reply).
    var next: NextReply?

    enum CodingKeys: String, CodingKey { case type, messageId, content, reasoning, message, error, step, sources, queue, next }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        type = c.value(.type, default: "")
        messageId = c.value(.messageId, default: "")
        content = c.value(.content, default: "")
        reasoning = c.value(.reasoning, default: "")
        message = c.maybe(.message)
        error = c.value(.error, default: "")
        step = c.maybe(.step)
        sources = c.list(.sources)
        queue = c.list(.queue)
        next = c.maybe(.next)
    }
}

// MARK: - Devices, pairing, settings

struct PairedDevice: Decodable, Equatable {
    var id = ""
    var name = ""
    var kind = ""
    var createdAt: Date?
    var lastSeen: Date?
    var current = false

    enum CodingKeys: String, CodingKey { case id, name, kind, createdAt, lastSeen, current }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.value(.id, default: "")
        name = c.value(.name, default: "")
        kind = c.value(.kind, default: "")
        createdAt = c.date(.createdAt)
        lastSeen = c.date(.lastSeen)
        current = c.value(.current, default: false)
    }
}

struct PairResponse: Decodable {
    var token = ""
    var device: PairedDevice?

    enum CodingKeys: String, CodingKey { case token, device }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        token = c.value(.token, default: "")
        device = c.maybe(.device)
    }
}

struct SendResponse: Decodable {
    var message: ChatMessage?
    var assistantId = ""

    enum CodingKeys: String, CodingKey { case message, assistantId }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        message = c.maybe(.message)
        assistantId = c.value(.assistantId, default: "")
    }
}

/// The answer of PUT /api/chats/{id}/messages/{message}/reaction: the reply with its reaction.
struct ReactionAnswer: Decodable {
    var message: ChatMessage?

    enum CodingKeys: String, CodingKey { case message }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        message = c.maybe(.message)
    }
}

struct RegenerateResponse: Decodable {
    var assistantId = ""

    enum CodingKeys: String, CodingKey { case assistantId }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        assistantId = c.value(.assistantId, default: "")
    }
}

struct ArchitectSettings: Decodable {
    var userName = ""
    /// The PC's master switch for web search (nil on a PC without it). Read only: the phone
    /// changes no settings.
    var webSearch: Bool?
    /// New chats start with web search switched on.
    var webSearchDefault = false
    /// Voice conversations (Architect 2.2): "hands-free" (a pause ends your turn) or "push" (hold to talk).
    var talkMode = "hands-free"
    /// Talking while Architect speaks stops it.
    var talkInterrupt = true

    enum CodingKeys: String, CodingKey { case userName, webSearch, webSearchDefault, talkMode, talkInterrupt }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        userName = c.value(.userName, default: "")
        webSearch = c.maybe(.webSearch)
        webSearchDefault = c.value(.webSearchDefault, default: false)
        talkMode = c.value(.talkMode, default: "hands-free") == "push" ? "push" : "hands-free"
        talkInterrupt = c.value(.talkInterrupt, default: true)
    }
}

struct ErrorBody: Decodable {
    var error = ""

    enum CodingKeys: String, CodingKey { case error }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        error = c.value(.error, default: "")
    }
}

// MARK: - Request bodies

struct PairRequest: Encodable {
    let code: String
    let name: String
    let kind: String
}

/// POST /api/chats. `projectId` and `tools` are only sent to a PC that lists "projects" and
/// "tools" (nil keys are left out of the JSON).
struct NewChatRequest: Encodable {
    let title: String
    let systemPrompt: String
    var projectId: String? = nil
    var tools: ChatToolsPatch? = nil
}

/// POST /api/chats/{id}/send and /queue. `effort` only to a PC that lists "effort"; `spoken`
/// (said in a voice conversation) only to a PC that lists "talk".
struct SendRequest: Encodable {
    let content: String
    let images: [String]
    var effort: String? = nil
    var spoken: Bool? = nil
}

/// POST /api/chats/{id}/messages/{message}/edit: the message with new words, sent again.
struct EditRequest: Encodable {
    let content: String
    var effort: String? = nil
}

/// POST /api/chats/{id}/messages/{message}/version: show another version (from 0).
struct VersionRequest: Encodable {
    let version: Int
}

/// PUT /api/chats/{id}/messages/{message}/reaction. No `value` takes the reaction back.
struct ReactionRequest: Encodable, Equatable {
    var value: String?
    var reasons: [String]? = nil
    var note: String? = nil
}

/// POST /api/speech: a sentence in Architect's voice (a WAV file comes back). The voice and its
/// speed are the PC's settings; `language` picks a voice that speaks it ("" = the chosen voice).
struct SpeechRequest: Encodable {
    let text: String
    var language: String? = nil
}

/// PATCH /api/chats/{id}: absent keys are left as they are; `projectId: ""` takes the chat out of
/// its project.
struct ChatPatch: Encodable {
    var title: String?
    var starred: Bool?
    var projectId: String? = nil
    var tools: ChatToolsPatch? = nil
    var effort: String? = nil
}

struct ModelIDRequest: Encodable {
    let id: String
}

struct EmptyBody: Encodable {}
