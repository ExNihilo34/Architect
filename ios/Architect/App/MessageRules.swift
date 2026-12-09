import Foundation

/// Message actions (Architect 2.2), the parts without a screen, so ArchitectTests can check them: which
/// actions a message offers, their words, the reasons a reply can get a thumbs down for, and the
/// bodies of the calls (docs/API.md, "Message actions"). The same rules as the web app
/// (architect/web/assets/ui/msgstate.js).
///
/// Like the Claude app: copy any message; edit one of yours and send it again; retry any reply;
/// earlier versions stay, with ‹ 1/2 › to go between them; a thumbs up or down on a reply, which
/// Architect learns from; delete a message. In a project chat or a thread, where Architect works by
/// itself, messages can't be edited or deleted and versions can't be switched.
enum MessageRules {
    /// architect/schema.py FEEDBACK_REASONS: what can be wrong with a reply.
    static let reasons = [
        "Not true", "Didn't do what I asked", "Too long", "Too short", "Should have searched the web", "Hard to follow", "Other",
    ]
    static let maxNote = 500

    enum Words {
        static let copy = "Copy"
        static let copied = "Copied"
        static let edit = "Edit"
        static let editTitle = "Edit your message"
        static let editHint = "Sending it again keeps the earlier version. Use the arrows to go back to it."
        static let cancel = "Cancel"
        static let send = "Send"
        static let emptyEdit = "Write something first."
        static let delete = "Delete"
        static let deleteTitle = "Delete this message?"
        static let deleteUser = "Your message and Architect’s reply to it are deleted from this chat."
        static let deleteUserAlone = "Your message is deleted from this chat."
        static let deleteReply = "This reply is deleted from this chat."
        static let deleteVersion = "Only the version you see is deleted. The other versions stay, and the one before it is shown."
        static let deleted = "Deleted."
        static let retry = "Retry"
        static let retryOlder = "Write this reply again. What came after it is kept as an earlier version."
        static let good = "Good reply"
        static let bad = "Bad reply"
        static let undoReaction = "Take back your rating"
        static let upTitle = "What did you like?"
        static let upPlaceholder = "Anything Architect should keep doing? (optional)"
        static let downTitle = "What went wrong?"
        static let downPlaceholder = "Tell Architect more (optional)"
        static let learns = "Architect learns from this. It stays on your PC."
        static let save = "Save"
        static let skip = "Skip"
        static let sendFeedback = "Send"
        static let thanks = "Thanks. Architect will keep that in mind."
        static let previous = "Previous version"
        static let next = "Next version"
        static let readAloud = "Read aloud"
        static let stopReading = "Stop reading"
        static let busy = "Wait until Architect has finished this reply."
    }

    /// The versions of a message: how many, and which one is shown (from 0).
    struct Versions: Equatable {
        let count: Int
        let index: Int

        /// "2 / 3"
        var text: String { "\(index + 1) / \(count)" }
        /// "Version 2 of 3"
        var label: String { "Version \(index + 1) of \(count)" }
    }

    /// What a message offers.
    struct Actions: Equatable {
        var copy = false
        var edit = false
        var react = false
        var retry = false
        var delete = false
        var versions = false
    }

    /// Can the person's messages in this chat be edited and deleted, and versions be switched?
    /// Not in a project chat or a thread (Architect works in those by itself), and not before the
    /// chat exists.
    static func editable(chatId: String?, kind: String) -> Bool {
        guard let chatId, !chatId.isEmpty else { return false }
        return kind.isEmpty
    }

    /// One of the person's own messages (not a note Architect sent itself in a thread).
    static func ownMessage(_ message: ChatMessage) -> Bool {
        message.isUser && !message.isFromArchitect
    }

    static func versions(_ message: ChatMessage) -> Versions? {
        let count = message.versionCount
        guard count >= 2 else { return nil }
        let index = (0..<count).contains(message.version) ? message.version : count - 1
        return Versions(count: count, index: index)
    }

    /// A message the PC knows by this id (not one still on its way).
    static func saved(_ message: ChatMessage) -> Bool {
        !message.id.isEmpty && !message.id.hasPrefix("local-") && !message.id.hasPrefix("pending-")
    }

    /// Which actions a message shows. `live`: a reply is being written in the chat (or a message
    /// is on its way): nothing that changes the chat can be used then. `newest`: the last reply.
    static func actions(for message: ChatMessage, chatId: String?, kind: String, live: Bool, newest: Bool) -> Actions {
        let edit = editable(chatId: chatId, kind: kind)
        var out = Actions()
        if message.isUser {
            let own = ownMessage(message)
            out.copy = own && !message.content.isEmpty
            out.edit = own && edit && !live && saved(message)
            out.delete = own && edit && !live && saved(message)
            out.versions = edit && versions(message) != nil
            return out
        }
        let written = !message.pending && (!message.content.isEmpty || !message.error.isEmpty)
        out.copy = written && !message.content.isEmpty
        out.react = written && !message.content.isEmpty && saved(message)
        out.retry = written && !live && (newest || edit)
        out.delete = written && edit && !live && saved(message)
        out.versions = edit && versions(message) != nil
        return out
    }

    /// The reaction of a reply ("up" or "down", its reasons and note), or nil.
    static func reaction(_ message: ChatMessage) -> Reaction? {
        guard let r = message.reaction, r.value == "up" || r.value == "down" else { return nil }
        var out = r
        out.reasons = r.value == "down" ? reasons.filter { r.reasons.contains($0) } : []
        return out
    }

    /// The body of PUT /api/chats/{id}/messages/{message}/reaction (value "" takes it back).
    static func reactionBody(value: String, reasons picked: [String] = [], note: String = "") -> ReactionRequest {
        guard value == "up" || value == "down" else { return ReactionRequest(value: nil) }
        var body = ReactionRequest(value: value)
        let chosen = value == "down" ? reasons.filter { picked.contains($0) } : []
        if !chosen.isEmpty {
            body.reasons = chosen
        }
        let text = String(note.trimmingCharacters(in: .whitespacesAndNewlines).prefix(maxNote))
        if !text.isEmpty {
            body.note = text
        }
        return body
    }

    /// What deleting `message` takes away, in words, for the confirmation.
    static func deleteText(messages: [ChatMessage], message: ChatMessage) -> String {
        if versions(message) != nil { return Words.deleteVersion }
        guard message.isUser else { return Words.deleteReply }
        guard let index = messages.firstIndex(where: { $0.id == message.id }) else { return Words.deleteUserAlone }
        let next = messages.index(after: index)
        return next < messages.count && !messages[next].isUser ? Words.deleteUser : Words.deleteUserAlone
    }

    /// The messages that stay on screen while the PC deletes `message` (it answers with the whole
    /// chat; this is only what is shown until then). A message of the person's goes with the
    /// replies after it; a message with versions is left alone (the PC decides what is shown next).
    static func without(_ message: ChatMessage, in messages: [ChatMessage]) -> [ChatMessage] {
        guard let index = messages.firstIndex(where: { $0.id == message.id }), versions(messages[index]) == nil else {
            return messages
        }
        var end = index + 1
        if messages[index].isUser {
            while end < messages.count && !messages[end].isUser {
                end += 1
            }
        }
        var out = messages
        out.removeSubrange(index..<end)
        return out
    }

    /// The person's message whose reply this is (for Retry of an older reply, and to keep the page
    /// at the start of a turn): the nearest message of the person's before it.
    static func askedBy(_ reply: ChatMessage, in messages: [ChatMessage]) -> ChatMessage? {
        guard let index = messages.firstIndex(where: { $0.id == reply.id }) else { return nil }
        return messages[..<index].last(where: { $0.isUser })
    }
}
