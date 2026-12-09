import Foundation

/// How much the model thinks before it answers (docs/API.md "Thinking"): the words and the rules,
/// as pure functions. The web app has the same in `architect/web/assets/ui/effort.js`.
///
/// The level belongs to a chat (`Chat.effort`, absent = Auto). It is sent with send and
/// regenerate, and changed with PATCH. Shown only when the PC lists "effort" in Status.features.
enum Effort {
    static let levels = ["auto", "off", "low", "medium", "high"]

    static let title = "Thinking"
    static let noThinking = "This model can't think before it answers."
    static let chooseModel = "Choose a model"
    static let footnote = "For this chat. More thinking can help with harder questions, but takes longer."

    static func isLevel(_ value: String) -> Bool {
        levels.contains(value)
    }

    /// A chat's stored level as the picker understands it ("" and unknown values are Auto).
    static func level(_ stored: String) -> String {
        isLevel(stored) ? stored : "auto"
    }

    static func label(_ level: String) -> String {
        switch level {
        case "off":
            return "Off"
        case "low":
            return "Low"
        case "medium":
            return "Medium"
        case "high":
            return "High"
        default:
            return "Auto"
        }
    }

    static func help(_ level: String) -> String {
        switch level {
        case "off":
            return "Answer straight away"
        case "low":
            return "Think briefly"
        case "medium":
            return "Think a normal amount"
        case "high":
            return "Think hard"
        default:
            return "The model's own setting"
        }
    }

    /// What the current model offers (Status.model.thinking / .effort).
    struct Offer: Equatable {
        /// false: it can't think (the picker says why and offers another model).
        let canThink: Bool
        /// The levels to show, "auto" first.
        let levels: [String]
    }

    /// Not known yet (never loaded, or an older PC): every level; the PC decides at send time.
    static func offer(thinking: Bool?, effort: [String]?) -> Offer {
        if thinking == false {
            return Offer(canThink: false, levels: [])
        }
        let rest = levels.filter { $0 != "auto" }
        if thinking == true, let effort {
            return Offer(canThink: true, levels: ["auto"] + rest.filter { effort.contains($0) })
        }
        return Offer(canThink: true, levels: levels)
    }

    /// What the button shows for a chat's level: a level the model doesn't offer is used as the
    /// next one up (Medium on a model with only Low and High is High), as the PC does.
    static func shown(_ stored: String, offer: Offer) -> String {
        let chosen = level(stored)
        if !offer.canThink || offer.levels.contains(chosen) { return chosen }
        let order = levels
        let from = order.firstIndex(of: chosen) ?? 0
        return ["low", "medium", "high"].first { candidate in
            offer.levels.contains(candidate) && (order.firstIndex(of: candidate) ?? 0) >= from
        } ?? "auto"
    }

    /// The Retry button of a reply that thought until it ran out of room.
    static func retryLabel(_ level: String) -> String {
        level == "off" ? "Retry without thinking" : "Retry with \(label(level)) thinking"
    }
}

/// Messages waiting to be sent (docs/API.md "Waiting messages"): the words and the small helpers.
/// The web app has the same in `architect/web/assets/ui/queuestate.js`.
enum QueueText {
    static let region = "Messages waiting to be sent"
    static let sendNow = "Send now"
    static let sendNowHint = "Stops the reply and sends this now"
    static let sendNowIdleHint = "Sends this now"
    static let edit = "Edit"
    static let remove = "Remove"
    static let editTitle = "Edit the waiting message"
    static let queued = "Added to the queue. It goes out when the reply finishes."
    static let queueButton = "Send when the reply finishes"

    /// The line above the rows.
    static func label(count: Int, generating: Bool) -> String {
        if generating {
            return count == 1 ? "1 message waiting · goes out when this reply finishes"
                : "\(count) messages waiting · they go out one by one when this reply finishes"
        }
        return count == 1 ? "1 message waiting · not sent yet" : "\(count) messages waiting · not sent yet"
    }

    /// One line of a waiting message: its text (white space folded), else what it carries.
    static func preview(_ item: QueuedMessage) -> String {
        let text = item.content.split(whereSeparator: { $0.isWhitespace || $0.isNewline }).joined(separator: " ")
        if !text.isEmpty {
            return text.count > 300 ? String(text.prefix(300)) + "…" : text
        }
        return item.images.count > 1 ? "\(item.images.count) images" : "Image"
    }
}
