import Foundation

/// The words of Projects (design 1.3) and the pure helpers the project screens draw from. The web
/// app has the same in `architect/web/assets/ui/projectops.js`.
enum ProjectText {
    static let empty = "A project keeps chats, instructions and files for one topic together."
    static let noChats = "No chats in this project yet."
    static let gone = "That project doesn't exist any more."
    static let fileGone = "That file isn't in the project any more."
    static let addInstructions = "Add instructions"
    static let instructionsHelp = "Tell the model how to answer in this project. This applies to every chat here."
    static let noFiles = "Add files the model should know: PDFs, documents, notes."
    static let placeholder = "Start a chat in this project"
    static let descriptionLabel = "What is it about? (optional)"
    static let descriptionHelp = "Only for you. The model doesn't read this."
    static let viewTextLine = "This is the text the model reads."
    static let noModel = "Load a model to see how much of this it can read."
    static let tooMuchSearch = "Too much to read at once. Architect picks the best passages for each message, and the model can search the files."
    static let tooMuchAuto = "Too much to read at once. Architect picks the best passages for each message. This model can't search the files itself, so answers may miss things."
    static let waiting = "Waiting…"
    static let reading = "Reading…"
    static let interrupted = "Upload interrupted."
    static let tooLarge = "This file is larger than 20 MB."
    static let emptyFile = "This file is empty."
    static let unreadable = "The file couldn't be read. Try adding it again."
    static let refusedFallback = "Architect couldn't add this file."
    static let deleted = "Project deleted"
    static let uploadBusy = "Another file is being uploaded. Try again in a moment."

    static let maxFileBytes: Int64 = 20 * 1024 * 1024
    static let undoSeconds: Double = 10

    static func noMatch(_ query: String) -> String {
        "No projects match \"\(query)\"."
    }

    static func name(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? "Project" : trimmed
    }

    static func plural(_ count: Int, _ one: String, _ many: String? = nil) -> String {
        "\(count) \(count == 1 ? one : (many ?? one + "s"))"
    }

    /// "5 files · 12 chats · 3 days ago" (ago is already worded, or "").
    static func metaLine(files: Int, chats: Int, ago: String) -> String {
        [plural(files, "file"), plural(chats, "chat"), ago].filter { !$0.isEmpty }.joined(separator: " · ")
    }

    /// "471 KB", "3.7 MB", "512 B".
    static func size(_ bytes: Int64) -> String {
        let value = max(0, bytes)
        if value < 1024 { return "\(value) B" }
        if value < 1024 * 1024 { return "\(Int((Double(value) / 1024).rounded())) KB" }
        return String(format: "%.1f MB", Double(value) / (1024 * 1024))
    }

    static func kindLabel(_ kind: String) -> String {
        switch kind {
        case "pdf":
            return "PDF"
        case "docx":
            return "Word"
        case "pptx":
            return "PowerPoint"
        case "xlsx":
            return "Excel"
        case "epub":
            return "EPUB"
        case "html":
            return "HTML"
        case "text":
            return "Text"
        default:
            return "File"
        }
    }

    /// A file row's second line, and whether it is a warning.
    static func fileLine(_ file: ProjectFile) -> (text: String, warn: Bool) {
        switch file.status {
        case "processing":
            return (reading, false)
        case "empty", "failed":
            let note = file.note.trimmingCharacters(in: .whitespacesAndNewlines)
            return (note.isEmpty ? "No text found in this file." : note, true)
        default:
            return ("\(kindLabel(file.kind)) · \(size(file.sizeBytes))", false)
        }
    }

    /// The capacity line of the Files section, or nil when there is nothing to say yet (no file the
    /// model can read). `fill` is 0...1; `warn` draws it in the warning colour; `bar` shows the bar.
    struct Capacity: Equatable {
        let text: String
        let fill: Double
        let warn: Bool
        let bar: Bool
    }

    static func capacity(_ knowledge: Knowledge?, files: [ProjectFile]) -> Capacity? {
        guard files.contains(where: { $0.status == "ready" }), let knowledge else { return nil }
        let context = knowledge.contextSize
        if context <= 0 || knowledge.mode.isEmpty {
            return Capacity(text: noModel, fill: 0, warn: false, bar: false)
        }
        let tokens = max(0, knowledge.tokens)
        let budget = knowledge.budget > 0 ? knowledge.budget : context
        if knowledge.mode == "full" {
            let percent = max(1, Int((Double(tokens) / Double(context) * 100).rounded()))
            let trimmed = knowledge.modelName.trimmingCharacters(in: .whitespacesAndNewlines)
            let model = trimmed.isEmpty ? "the model" : trimmed
            return Capacity(text: "Read in full with every message · \(percent) % of \(model)'s context size",
                            fill: min(1, Double(tokens) / Double(budget)), warn: false, bar: true)
        }
        return Capacity(text: knowledge.mode == "search" ? tooMuchSearch : tooMuchAuto, fill: 1, warn: true, bar: true)
    }

    /// About how many tokens a text is, as the PC counts (errs on the high side).
    static func estimatedTokens(_ text: String) -> Int {
        var ascii = 0
        var other = 0
        for scalar in text.unicodeScalars {
            if scalar.value < 0x80 {
                ascii += 1
            } else {
                other += 1
            }
        }
        return Int((Double(ascii) / 3 + Double(other) / 1.5).rounded(.up))
    }

    /// The line under the instructions field once they take a tenth of the context or more.
    static func instructionsWarning(_ text: String, contextSize: Int?) -> String {
        guard let context = contextSize, context > 0 else { return "" }
        let tokens = estimatedTokens(text)
        if Double(tokens) < Double(context) / 10 { return "" }
        return "These instructions use \(tokens.formatted()) of this model's context size of \(context.formatted()) tokens."
    }

    /// The first lines of the instructions for the project screen (at most 4 lines, 280 characters).
    static func instructionsPreview(_ text: String) -> String {
        let lines = text.replacingOccurrences(of: "\r", with: "")
            .components(separatedBy: "\n")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
            .prefix(4)
        let joined = lines.joined(separator: "\n")
        if joined.count > 280 {
            return String(joined.prefix(279)).trimmingCharacters(in: .whitespacesAndNewlines) + "…"
        }
        return joined
    }

    /// The projects whose name or description contains the query (any case).
    static func filter(_ list: [ProjectSummary], query: String) -> [ProjectSummary] {
        let needle = query.trimmingCharacters(in: .whitespacesAndNewlines)
        if needle.isEmpty { return list }
        return list.filter {
            $0.displayName.localizedCaseInsensitiveContains(needle) || $0.description.localizedCaseInsensitiveContains(needle)
        }
    }
}
