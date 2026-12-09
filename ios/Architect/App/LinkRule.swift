import Foundation

/// The live link rule (design 1.1, "Links in a reply"): while a reply is being written in a chat
/// whose context may hold outside text (it is in a project, or a reply of it used a tool or has
/// sources), a link stays a link only when its exact address is one of the chat's sources or was
/// typed by the user in this chat. Every other link is shown as "label (address)" with the address
/// as code, as the PC stores it in the finished reply. The PC enforces this for the stored text;
/// this covers the moments before it is finished. The web app has the same in steps.js.
enum LinkRule {
    /// Does the rule apply to a reply in this chat?
    static func applies(projectId: String, messages: [ChatMessage]) -> Bool {
        if !projectId.isEmpty { return true }
        return messages.contains { !$0.steps.isEmpty || !$0.sources.isEmpty }
    }

    /// The addresses a reply in this chat may link to: every web source of the chat and every
    /// address the user typed in it.
    static func allowed(messages: [ChatMessage]) -> Set<String> {
        var allowed = Set<String>()
        for message in messages {
            if message.isUser {
                allowed.formUnion(addresses(in: message.content))
            }
            for source in message.sources {
                let address = canonical(source.url)
                if !address.isEmpty {
                    allowed.insert(address)
                }
            }
        }
        return allowed
    }

    static func isAllowed(_ url: URL, in allowed: Set<String>) -> Bool {
        let address = canonical(url.absoluteString)
        return !address.isEmpty && allowed.contains(address)
    }

    /// An address in the form two addresses are compared in (architect/tools/prompt.py,
    /// canonical_address): scheme and host in lower case, no #fragment, "/" for an empty path,
    /// https:// before a bare "www."; path and query exactly as they are. "" for anything that
    /// isn't http, https or mailto.
    static func canonical(_ raw: String) -> String {
        var visible = String.UnicodeScalarView()
        visible.append(contentsOf: raw.trimmingCharacters(in: .whitespacesAndNewlines).unicodeScalars.filter { $0.value >= 0x20 && $0.value != 0x7F })
        var url = String(visible)
        if url.isEmpty || url.contains(where: { $0.isWhitespace }) { return "" }
        if url.lowercased().hasPrefix("www.") {
            url = "https://" + url
        }
        if url.lowercased().hasPrefix("mailto:") {
            let rest = String(url.dropFirst(7))
            let query = rest.firstIndex(of: "?")
            let address = query.map { String(rest[..<$0]) } ?? rest
            guard address.contains("@") else { return "" }
            return "mailto:" + address.lowercased() + (query.map { String(rest[$0...]) } ?? "")
        }
        guard let head = url.range(of: "^https?://[^/?#\\\\]+", options: [.regularExpression, .caseInsensitive]) else { return "" }
        var rest = String(url[head.upperBound...])
        if let hash = rest.firstIndex(of: "#") {
            rest = String(rest[..<hash])
        }
        if !rest.hasPrefix("/") {
            rest = "/" + rest
        }
        return url[head].lowercased() + rest
    }

    /// Every web and e-mail address in a text the user typed, canonical. A bare host
    /// ("example.org/page") counts with both https and http in front.
    static func addresses(in text: String) -> Set<String> {
        var found = Set<String>()
        guard !text.isEmpty, let detector = try? NSDataDetector(types: NSTextCheckingResult.CheckingType.link.rawValue) else { return found }
        let whole = NSRange(text.startIndex..<text.endIndex, in: text)
        for match in detector.matches(in: text, options: [], range: whole) {
            guard let url = match.url, let range = Range(match.range, in: text) else { continue }
            let typed = String(text[range])
            let lowered = typed.lowercased()
            if lowered.hasPrefix("http://") || lowered.hasPrefix("https://") || lowered.hasPrefix("mailto:") || lowered.hasPrefix("www.") {
                insert(canonical(typed), into: &found)
            } else if url.scheme?.lowercased() == "mailto" {
                insert(canonical(url.absoluteString), into: &found)
            } else {
                insert(canonical("https://" + typed), into: &found)
                insert(canonical("http://" + typed), into: &found)
            }
        }
        return found
    }

    private static func insert(_ address: String, into set: inout Set<String>) {
        if !address.isEmpty {
            set.insert(address)
        }
    }
}
