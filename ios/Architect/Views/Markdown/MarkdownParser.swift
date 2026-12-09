import Foundation

/// One item of a bullet, numbered or task list.
struct MarkdownListItem: Identifiable, Equatable {
    let id: Int
    let level: Int
    let ordinal: Int?
    let checked: Bool?
    var text: String
}

enum MarkdownBlockKind: Equatable {
    case heading(level: Int, text: String)
    case paragraph(String)
    case code(language: String, code: String)
    case list([MarkdownListItem])
    case quote(String)
    case table(header: [String], rows: [[String]])
    case rule
}

struct MarkdownBlock: Identifiable, Equatable {
    let id: Int
    let kind: MarkdownBlockKind
}

/// A small, forgiving block parser for model output: headings, paragraphs, fenced code (an
/// unclosed fence while streaming runs to the end), bullet/numbered/task lists, quotes, GFM
/// tables and rules. Inline syntax is left to `AttributedString(markdown:)`.
enum MarkdownParser {
    static func parse(_ source: String) -> [MarkdownBlock] {
        let lines = source.replacingOccurrences(of: "\r\n", with: "\n").components(separatedBy: "\n")
        var kinds: [MarkdownBlockKind] = []
        var paragraph: [String] = []
        var items: [MarkdownListItem] = []
        var quote: [String] = []

        func flushParagraph() {
            if !paragraph.isEmpty {
                kinds.append(.paragraph(paragraph.joined(separator: "\n")))
                paragraph.removeAll()
            }
        }
        func flushList() {
            if !items.isEmpty {
                kinds.append(.list(items))
                items.removeAll()
            }
        }
        func flushQuote() {
            if !quote.isEmpty {
                kinds.append(.quote(quote.joined(separator: "\n")))
                quote.removeAll()
            }
        }
        func flushAll() {
            flushParagraph()
            flushList()
            flushQuote()
        }

        var index = 0
        while index < lines.count {
            let line = lines[index]
            let trimmed = line.trimmingCharacters(in: .whitespaces)

            // Fenced code block.
            if let fence = fenceMarker(trimmed) {
                flushAll()
                let info = String(trimmed.dropFirst(fence.count)).trimmingCharacters(in: .whitespaces)
                let language = info.split(separator: " ").first.map(String.init) ?? ""
                let fenceCharacter = fence.first ?? "`"
                var body: [String] = []
                index += 1
                while index < lines.count {
                    let candidate = lines[index].trimmingCharacters(in: .whitespaces)
                    if candidate.count >= fence.count && candidate.allSatisfy({ $0 == fenceCharacter }) {
                        break
                    }
                    body.append(lines[index])
                    index += 1
                }
                kinds.append(.code(language: language, code: body.joined(separator: "\n")))
                index += 1
                continue
            }

            // Blank line: ends paragraphs and quotes; a list continues if another item follows.
            if trimmed.isEmpty {
                flushParagraph()
                flushQuote()
                if !items.isEmpty {
                    let next = nextNonBlankLine(in: lines, after: index)
                    if next == nil || listItemInfo(next ?? "") == nil {
                        flushList()
                    }
                }
                index += 1
                continue
            }

            if let heading = headingInfo(trimmed) {
                flushAll()
                kinds.append(.heading(level: heading.level, text: heading.text))
                index += 1
                continue
            }

            if isRule(trimmed) {
                flushAll()
                kinds.append(.rule)
                index += 1
                continue
            }

            if trimmed.contains("|"), index + 1 < lines.count, isTableSeparator(lines[index + 1]) {
                flushAll()
                let header = tableCells(trimmed)
                var rows: [[String]] = []
                index += 2
                while index < lines.count {
                    let rowLine = lines[index].trimmingCharacters(in: .whitespaces)
                    if rowLine.isEmpty || !rowLine.contains("|") { break }
                    rows.append(tableCells(rowLine))
                    index += 1
                }
                kinds.append(.table(header: header, rows: rows))
                continue
            }

            if trimmed.hasPrefix(">") {
                flushParagraph()
                flushList()
                var text = String(trimmed.dropFirst())
                if text.hasPrefix(" ") { text.removeFirst() }
                quote.append(text)
                index += 1
                continue
            }

            if let info = listItemInfo(line) {
                flushParagraph()
                flushQuote()
                var text = info.text
                var checked: Bool? = nil
                if text.hasPrefix("[ ] ") {
                    checked = false
                    text = String(text.dropFirst(4))
                } else if text.hasPrefix("[x] ") || text.hasPrefix("[X] ") {
                    checked = true
                    text = String(text.dropFirst(4))
                }
                items.append(MarkdownListItem(id: items.count, level: info.level, ordinal: info.ordinal, checked: checked, text: text))
                index += 1
                continue
            }

            // An indented line right after a list item continues that item.
            if !items.isEmpty, let first = line.first, first == " " || first == "\t" {
                items[items.count - 1].text += " " + trimmed
                index += 1
                continue
            }

            flushList()
            flushQuote()
            paragraph.append(line)
            index += 1
        }
        flushAll()

        var blocks: [MarkdownBlock] = []
        for (offset, kind) in kinds.enumerated() {
            blocks.append(MarkdownBlock(id: offset, kind: kind))
        }
        return blocks
    }

    // MARK: Line classifiers

    static func fenceMarker(_ trimmed: String) -> String? {
        for character in ["`", "~"] {
            let marker = String(repeating: character, count: 3)
            if trimmed.hasPrefix(marker) {
                let run = trimmed.prefix(while: { String($0) == character })
                return String(run)
            }
        }
        return nil
    }

    static func headingInfo(_ trimmed: String) -> (level: Int, text: String)? {
        let hashes = trimmed.prefix(while: { $0 == "#" })
        let level = hashes.count
        guard level >= 1 && level <= 6 else { return nil }
        let rest = trimmed.dropFirst(level)
        if rest.isEmpty { return (level, "") }
        guard rest.first == " " else { return nil }
        var text = rest.trimmingCharacters(in: .whitespaces)
        // Optional closing hashes: "## Title ##"
        while text.hasSuffix("#") { text.removeLast() }
        return (level, text.trimmingCharacters(in: .whitespaces))
    }

    static func isRule(_ trimmed: String) -> Bool {
        let compact = trimmed.filter { $0 != " " }
        guard compact.count >= 3, let first = compact.first, first == "-" || first == "*" || first == "_" else {
            return false
        }
        return compact.allSatisfy { $0 == first }
    }

    static func listItemInfo(_ line: String) -> (level: Int, ordinal: Int?, text: String)? {
        let indent = line.prefix(while: { $0 == " " || $0 == "\t" })
        var spaces = 0
        for character in indent {
            spaces += character == "\t" ? 4 : 1
        }
        let rest = line.dropFirst(indent.count)
        guard let first = rest.first else { return nil }
        let level = min(spaces / 2, 4)

        if first == "-" || first == "*" || first == "+" {
            let afterMarker = rest.dropFirst()
            guard afterMarker.first == " " else { return nil }
            return (level, nil, String(afterMarker.dropFirst()))
        }

        let digits = rest.prefix(while: { $0.isASCII && $0.isNumber })
        guard !digits.isEmpty, digits.count <= 9 else { return nil }
        let afterDigits = rest.dropFirst(digits.count)
        guard let marker = afterDigits.first, marker == "." || marker == ")" else { return nil }
        let afterMarker = afterDigits.dropFirst()
        guard afterMarker.first == " " else { return nil }
        return (level, Int(String(digits)), String(afterMarker.dropFirst()))
    }

    static func isTableSeparator(_ line: String) -> Bool {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        guard trimmed.contains("-"), trimmed.contains("|") || trimmed.contains(":") else { return false }
        return trimmed.allSatisfy { $0 == "|" || $0 == "-" || $0 == ":" || $0 == " " }
    }

    static func tableCells(_ line: String) -> [String] {
        var text = line.trimmingCharacters(in: .whitespaces)
        if text.hasPrefix("|") { text.removeFirst() }
        if text.hasSuffix("|") { text.removeLast() }
        return text.components(separatedBy: "|").map { $0.trimmingCharacters(in: .whitespaces) }
    }

    private static func nextNonBlankLine(in lines: [String], after index: Int) -> String? {
        var cursor = index + 1
        while cursor < lines.count {
            if !lines[cursor].trimmingCharacters(in: .whitespaces).isEmpty {
                return lines[cursor]
            }
            cursor += 1
        }
        return nil
    }
}
