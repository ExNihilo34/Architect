import Foundation

// The JSON added in Architect 2.0 (docs/API.md: "Tools in a chat", "Waiting messages", Projects,
// Thinking, Screen control). Decoded as tolerantly as Models.swift: server strings stay strings
// (never Swift enums), unknown values fall back, and a list element that can't be read is left out
// instead of failing the message or the chat (see `KeyedDecodingContainer.list`).

// MARK: - Steps and sources (Message.steps, Message.sources, the "step" stream event)

/// One use of a tool in a reply. A step without an `id` can't be merged or shown and is left out
/// of its list (decoding it throws, which `list` turns into "skip this element").
struct ToolStep: Decodable, Equatable, Identifiable {
    static let statuses: Set<String> = ["running", "waiting", "done", "error", "refused", "stopped"]

    var id = ""
    var kind = ""
    var tool = ""
    var status = ""
    var title = ""
    var detail = ""
    var result = ""
    var error = ""
    var ms: Int?
    /// The length of the reply's thinking when the step began (its place in the work row).
    var at: Int?
    /// The question on the PC's bar while the step is "waiting".
    var ask = ""
    /// A screen step whose action was carried out.
    var acted = false

    init(id: String, kind: String = "", status: String = "done", title: String = "", detail: String = "",
         result: String = "", error: String = "", at: Int? = nil) {
        self.id = id
        self.kind = kind
        self.status = status
        self.title = title
        self.detail = detail
        self.result = result
        self.error = error
        self.at = at
    }

    enum CodingKeys: String, CodingKey { case id, kind, tool, status, title, detail, result, error, ms, at, ask, acted }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let id: String = c.value(.id, default: "")
        if id.isEmpty {
            throw DecodingError.dataCorruptedError(forKey: .id, in: c, debugDescription: "A step needs an id.")
        }
        self.id = id
        kind = c.value(.kind, default: "")
        tool = c.value(.tool, default: "")
        status = c.value(.status, default: "")
        title = c.value(.title, default: "")
        detail = c.value(.detail, default: "")
        result = c.value(.result, default: "")
        error = c.value(.error, default: "")
        ms = c.maybe(.ms)
        at = c.maybe(.at)
        ask = c.value(.ask, default: "")
        acted = c.value(.acted, default: false)
    }

    /// The status as it is drawn: an unknown one counts as finished.
    var shownStatus: String { ToolStep.statuses.contains(status) ? status : "done" }

    /// Running, or waiting for an answer on the PC.
    var isActive: Bool { status == "running" || status == "waiting" }

    var failed: Bool { status == "error" || status == "refused" }

    /// The SF Symbol for the step's kind; an unknown kind gets the generic one.
    var symbol: String {
        switch kind {
        case "search":
            return "magnifyingglass"
        case "page":
            return "doc.text"
        case "files":
            return "folder"
        case "screen":
            return "display"
        default:
            return "wrench.and.screwdriver"
        }
    }
}

/// Something a reply could cite. Only `web` and `file` sources with a whole number of 1 or more
/// are kept (anything else is left out of the list, as the web app does).
struct Source: Decodable, Equatable, Identifiable {
    var n = 0
    var kind = "web"
    var title = ""
    var url = ""
    var site = ""
    var read = false
    var cited = false
    var fileId = ""
    /// "page 3", "sheet Costs" (the JSON key is `where`).
    var place = ""
    var quote = ""

    var id: Int { n }

    init(n: Int, kind: String = "web", title: String = "", url: String = "", site: String = "",
         read: Bool = false, cited: Bool = false, fileId: String = "", place: String = "") {
        self.n = n
        self.kind = kind
        self.title = title
        self.url = url
        self.site = site
        self.read = read
        self.cited = cited
        self.fileId = fileId
        self.place = place
    }

    enum CodingKeys: String, CodingKey {
        case n, kind, title, url, site, read, cited, fileId, quote
        case place = "where"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        guard let number: Int = c.maybe(.n), number >= 1 else {
            throw DecodingError.dataCorruptedError(forKey: .n, in: c, debugDescription: "A source needs a number.")
        }
        let kind: String = c.value(.kind, default: "")
        guard kind == "web" || kind == "file" else {
            throw DecodingError.dataCorruptedError(forKey: .kind, in: c, debugDescription: "Unknown kind of source.")
        }
        n = number
        self.kind = kind
        title = c.value(.title, default: "")
        url = c.value(.url, default: "")
        site = c.value(.site, default: "")
        read = c.value(.read, default: false)
        cited = c.value(.cited, default: false)
        fileId = c.value(.fileId, default: "")
        place = c.value(.place, default: "")
        quote = c.value(.quote, default: "")
    }
}

// MARK: - Chat switches, the queue, screen control

/// The switches of one chat (Chat.tools). Absent means web search off.
struct ChatTools: Decodable, Equatable {
    var web = false
    var webBy = ""

    init() {}

    enum CodingKeys: String, CodingKey { case web, webBy }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        web = c.value(.web, default: false)
        webBy = c.value(.webBy, default: "")
    }
}

/// A message typed while a reply was being written, waiting on the PC (Chat.queue).
struct QueuedMessage: Decodable, Equatable, Identifiable {
    var id = ""
    var content = ""
    var images: [String] = []
    var via = ""
    var createdAt: Date?
    var effort = ""

    init(id: String, content: String, images: [String] = []) {
        self.id = id
        self.content = content
        self.images = images
    }

    enum CodingKeys: String, CodingKey { case id, content, images, via, createdAt, effort }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let id: String = c.value(.id, default: "")
        if id.isEmpty {
            throw DecodingError.dataCorruptedError(forKey: .id, in: c, debugDescription: "A waiting message needs an id.")
        }
        self.id = id
        content = c.value(.content, default: "")
        images = c.list(.images)
        via = c.value(.via, default: "")
        createdAt = c.date(.createdAt)
        effort = c.value(.effort, default: "")
    }
}

/// `done.next`: the waiting message that went out as the reply finished.
struct NextReply: Decodable, Equatable {
    var messageId = ""
    var assistantId = ""

    enum CodingKeys: String, CodingKey { case messageId, assistantId }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        messageId = c.value(.messageId, default: "")
        assistantId = c.value(.assistantId, default: "")
    }
}

/// Status.screen (absent on a PC without screen control). The phone only reads `active`, to show
/// the banner with Stop and to hold back sending; it can never switch screen control on.
struct ScreenStatus: Decodable, Equatable {
    var enabled = false
    var available = ""
    var checked = false
    var model = ""
    var active = false
    var chatId = ""
    var action = 0
    var maxActions = 0
    var state = ""
    var phase = ""
    var seconds = 0
    var ask = ""

    init() {}

    enum CodingKeys: String, CodingKey {
        case enabled, available, checked, model, active, chatId, action, maxActions, state, phase, seconds, ask
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        enabled = c.value(.enabled, default: false)
        available = c.value(.available, default: "")
        checked = c.value(.checked, default: false)
        model = c.value(.model, default: "")
        active = c.value(.active, default: false)
        chatId = c.value(.chatId, default: "")
        action = c.value(.action, default: 0)
        maxActions = c.value(.maxActions, default: 0)
        state = c.value(.state, default: "")
        phase = c.value(.phase, default: "")
        seconds = c.value(.seconds, default: 0)
        ask = c.value(.ask, default: "")
    }
}

/// The answer of POST /api/chats/{id}/queue, PATCH and DELETE of one waiting message. `sent` is
/// there when nothing was being written and the message went out at once.
struct QueueResponse: Decodable {
    var queue: [QueuedMessage] = []
    var sent: SendResponse?

    enum CodingKeys: String, CodingKey { case queue, sent }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        queue = c.list(.queue)
        sent = c.maybe(.sent)
    }
}

// MARK: - Projects

/// One entry of GET /api/projects (`files` and `chats` are counts here).
struct ProjectSummary: Decodable, Equatable, Identifiable, Hashable {
    var id = ""
    var name = ""
    var description = ""
    var starred = false
    var updatedAt: Date?
    var files = 0
    var chats = 0

    init(id: String, name: String, description: String = "", starred: Bool = false, files: Int = 0, chats: Int = 0) {
        self.id = id
        self.name = name
        self.description = description
        self.starred = starred
        self.files = files
        self.chats = chats
    }

    init(project: Project) {
        self.init(id: project.id, name: project.name, description: project.description, starred: project.starred,
                  files: project.files.count, chats: project.chats)
        updatedAt = project.updatedAt
    }

    enum CodingKeys: String, CodingKey { case id, name, description, starred, updatedAt, files, chats }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let id: String = c.value(.id, default: "")
        if id.isEmpty {
            throw DecodingError.dataCorruptedError(forKey: .id, in: c, debugDescription: "A project needs an id.")
        }
        self.id = id
        name = c.value(.name, default: "")
        description = c.value(.description, default: "")
        starred = c.value(.starred, default: false)
        updatedAt = c.date(.updatedAt)
        files = c.value(.files, default: 0)
        chats = c.value(.chats, default: 0)
    }

    var displayName: String { ProjectText.name(name) }
}

/// A file of a project.
struct ProjectFile: Decodable, Equatable, Identifiable, Hashable {
    var id = ""
    var name = ""
    var kind = ""
    var sizeBytes: Int64 = 0
    var addedAt: Date?
    var addedBy = ""
    var status = ""
    var note = ""
    var textChars = 0
    var pages = 0
    var truncated = false

    init(id: String, name: String, kind: String = "text", sizeBytes: Int64 = 0, status: String = "ready", note: String = "") {
        self.id = id
        self.name = name
        self.kind = kind
        self.sizeBytes = sizeBytes
        self.status = status
        self.note = note
    }

    enum CodingKeys: String, CodingKey {
        case id, name, kind, sizeBytes, addedAt, addedBy, status, note, textChars, pages, truncated
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let id: String = c.value(.id, default: "")
        if id.isEmpty {
            throw DecodingError.dataCorruptedError(forKey: .id, in: c, debugDescription: "A file needs an id.")
        }
        self.id = id
        name = c.value(.name, default: "")
        kind = c.value(.kind, default: "")
        sizeBytes = c.value(.sizeBytes, default: Int64(0))
        addedAt = c.date(.addedAt)
        addedBy = c.value(.addedBy, default: "")
        status = c.value(.status, default: "")
        note = c.value(.note, default: "")
        textChars = c.value(.textChars, default: 0)
        pages = c.value(.pages, default: 0)
        truncated = c.value(.truncated, default: false)
    }

    var displayName: String {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? "File" : trimmed
    }
}

/// How a project's files reach the selected model (Project.knowledge).
struct Knowledge: Decodable, Equatable {
    /// "full", "search", "auto", or "" when no model is selected.
    var mode = ""
    var tokens = 0
    var budget = 0
    var contextSize = 0
    var exact = false
    var modelId = ""
    var modelName = ""
    var canSearch = false

    init() {}

    enum CodingKeys: String, CodingKey { case mode, tokens, budget, contextSize, exact, modelId, modelName, canSearch }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        mode = c.value(.mode, default: "")
        tokens = c.value(.tokens, default: 0)
        budget = c.value(.budget, default: 0)
        contextSize = c.value(.contextSize, default: 0)
        exact = c.value(.exact, default: false)
        modelId = c.value(.modelId, default: "")
        modelName = c.value(.modelName, default: "")
        canSearch = c.value(.canSearch, default: false)
    }
}

/// GET /api/projects/{id}: the summary with the files as a list, plus the rest.
struct Project: Decodable, Equatable, Identifiable {
    var id = ""
    var name = ""
    var description = ""
    var starred = false
    var createdAt: Date?
    var updatedAt: Date?
    var chats = 0
    var instructions = ""
    var instructionsBy = ""
    var files: [ProjectFile] = []
    var knowledge: Knowledge?

    enum CodingKeys: String, CodingKey {
        case id, name, description, starred, createdAt, updatedAt, chats, instructions, instructionsBy, files, knowledge
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = c.value(.id, default: "")
        name = c.value(.name, default: "")
        description = c.value(.description, default: "")
        starred = c.value(.starred, default: false)
        createdAt = c.date(.createdAt)
        updatedAt = c.date(.updatedAt)
        chats = c.value(.chats, default: 0)
        instructions = c.value(.instructions, default: "")
        instructionsBy = c.value(.instructionsBy, default: "")
        files = c.list(.files)
        knowledge = c.maybe(.knowledge)
    }

    var displayName: String { ProjectText.name(name) }

    /// Files are still being read: the project screen asks again every second.
    var stillReading: Bool { files.contains { $0.status == "processing" } }
}

/// One piece of a file's text (GET /api/projects/{id}/files/{fileId}/text).
struct FileTextPage: Decodable {
    var text = ""
    var offset = 0
    var total = 0

    enum CodingKeys: String, CodingKey { case text, offset, total }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        text = c.value(.text, default: "")
        offset = c.value(.offset, default: 0)
        total = c.value(.total, default: 0)
    }
}

// MARK: - Request bodies (2.0)

/// The web switch of a chat in POST /api/chats and PATCH /api/chats/{id}. The phone never sends
/// `screen`: screen control can only be switched on at the PC itself.
struct ChatToolsPatch: Encodable, Equatable {
    var web: Bool?
}

struct RegenerateRequest: Encodable {
    var force: String?
    var effort: String?
    /// An older reply to write again (Architect 2.2): it and what came after it are kept as an
    /// earlier version. Absent: the last reply.
    var messageId: String? = nil
}

struct QueueEditRequest: Encodable {
    let content: String
}

struct NewProjectRequest: Encodable {
    let name: String
    let description: String
}

struct ProjectPatch: Encodable {
    var name: String?
    var description: String?
    var instructions: String?
    var starred: Bool?
}

/// POST /api/projects/{id}/files: the file as base64 in JSON. The app sends it as `UploadBody`
/// writes it, which is the same JSON.
struct FileUpload: Encodable {
    let name: String
    let data: String
}

/// The body of POST /api/projects/{id}/files, `{"name":"…","data":"<base64>"}`, written to a file
/// piece by piece: a 20 MB file is never in memory whole, nor its base64 (about 27 MB).
enum UploadBody {
    /// Bytes read at a time: a multiple of 3, so the pieces' base64 joins up without padding.
    static let chunkBytes = 3 * 256 * 1024

    /// Writes the body for the file at `source` (sent as `name`) to `destination`, replacing
    /// what is there.
    static func write(name: String, from source: URL, to destination: URL, chunkBytes: Int = UploadBody.chunkBytes) throws {
        guard FileManager.default.createFile(atPath: destination.path, contents: nil) else {
            throw CocoaError(.fileWriteUnknown)
        }
        let output = try FileHandle(forWritingTo: destination)
        defer { try? output.close() }
        let input = try FileHandle(forReadingFrom: source)
        defer { try? input.close() }

        // The name as a JSON string (quotes and escapes included).
        let quotedName = try JSONEncoder().encode(name)
        var head = Data("{\"name\":".utf8)
        head.append(quotedName)
        head.append(Data(",\"data\":\"".utf8))
        try output.write(contentsOf: head)
        // Only whole groups of 3 bytes are encoded before the end; the rest waits for the next piece.
        var carry = Data()
        while true {
            let more = try autoreleasepool { () throws -> Bool in
                guard let piece = try input.read(upToCount: max(3, chunkBytes)), !piece.isEmpty else { return false }
                var bytes = carry
                bytes.append(piece)
                let whole = bytes.count - bytes.count % 3
                try output.write(contentsOf: Data(bytes.prefix(whole)).base64EncodedData())
                carry = Data(bytes.dropFirst(whole))
                return true
            }
            if !more { break }
        }
        if !carry.isEmpty {
            try output.write(contentsOf: carry.base64EncodedData())
        }
        try output.write(contentsOf: Data("\"}".utf8))
    }
}
