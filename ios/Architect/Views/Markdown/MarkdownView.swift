import SwiftUI
import UIKit

/// Renders a reply's markdown with native text: blocks from `MarkdownParser`, inline styles from
/// `AttributedString(markdown:)`. Never interprets HTML, and never loads a picture (SwiftUI's
/// `Text` draws no images from markdown, so `![x](https://…)` can't make the phone fetch anything).
struct MarkdownView: View {
    let text: String
    /// The live link rule while a reply is written (design 1.1, "Links in a reply"): only these
    /// addresses stay links; any other is shown as "label (address)". nil: every http, https and
    /// mailto link stays a link (the PC has already checked a finished reply).
    var allowed: Set<String>? = nil

    var body: some View {
        let blocks = MarkdownParser.parse(text)
        VStack(alignment: .leading, spacing: 14) {
            ForEach(blocks) { block in
                // Equatable: while a reply is written out (a change on every frame), only the
                // block that grew is drawn again; the ones above it are left alone.
                MarkdownBlockView(block: block, allowed: allowed)
                    .equatable()
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// Inline markdown (bold, italic, strikethrough, code, links) as an AttributedString.
enum InlineMarkdown {
    /// `allowed`: the live link rule (see `MarkdownView.allowed`). A link to any other address
    /// loses its link and is followed by " (address)" with the address as code, once per link.
    static func render(_ source: String, allowed: Set<String>? = nil) -> AttributedString {
        let options = AttributedString.MarkdownParsingOptions(
            interpretedSyntax: .inlineOnlyPreservingWhitespace,
            failurePolicy: .returnPartiallyParsedIfPossible
        )
        let parsed = (try? AttributedString(markdown: source, options: options)) ?? AttributedString(source)
        var result = AttributedString()
        // A refused link whose address is still to be written after its label (a label in
        // several styles comes as several runs with the same link).
        var refused: URL? = nil
        for run in parsed.runs {
            var piece = AttributedString(parsed[run.range])
            if let pending = refused, run.link != pending {
                result.append(addressNote(pending))
                refused = nil
            }
            if let intent = run.inlinePresentationIntent, intent.contains(.code) {
                let codeFont: Font = Theme.Typeface.inlineCode
                let codeBackground: Color = Theme.surface
                piece.font = codeFont
                piece.backgroundColor = codeBackground
            }
            if let url = run.link {
                let scheme = url.scheme?.lowercased() ?? ""
                if scheme != "http" && scheme != "https" && scheme != "mailto" {
                    piece.link = nil
                } else if let allowed, !LinkRule.isAllowed(url, in: allowed) {
                    piece.link = nil
                    refused = url
                } else {
                    let linkColor: Color = Theme.accent
                    piece.foregroundColor = linkColor
                }
            }
            result.append(piece)
        }
        if let pending = refused {
            result.append(addressNote(pending))
        }
        return result
    }

    /// " (address)" after the label of a link that may not be followed, the address as code.
    private static func addressNote(_ url: URL) -> AttributedString {
        var address = AttributedString(url.absoluteString)
        let codeFont: Font = Theme.Typeface.inlineCode
        let codeBackground: Color = Theme.surface
        address.font = codeFont
        address.backgroundColor = codeBackground
        var note = AttributedString(" (")
        note.append(address)
        note.append(AttributedString(")"))
        return note
    }
}

private struct MarkdownBlockView: View, Equatable {
    let block: MarkdownBlock
    let allowed: Set<String>?

    nonisolated static func == (lhs: MarkdownBlockView, rhs: MarkdownBlockView) -> Bool {
        lhs.block == rhs.block && lhs.allowed == rhs.allowed
    }

    var body: some View {
        switch block.kind {
        case .heading(let level, let text):
            Text(InlineMarkdown.render(text, allowed: allowed))
                .font(MarkdownBlockView.headingFont(level))
                .foregroundStyle(Theme.text)
                .padding(.top, level <= 2 ? 6 : 2)
                .accessibilityAddTraits(.isHeader)
        case .paragraph(let text):
            Text(InlineMarkdown.render(text, allowed: allowed))
                .font(.body)
                .foregroundStyle(Theme.text)
                .lineSpacing(5)
                .fixedSize(horizontal: false, vertical: true)
        case .code(let language, let code):
            CodeBlockView(language: language, code: code)
        case .list(let items):
            ListBlockView(items: items, allowed: allowed)
        case .quote(let text):
            HStack(alignment: .top, spacing: Theme.Space.sm) {
                Rectangle()
                    .fill(Theme.borderStrong)
                    .frame(width: 2)
                Text(InlineMarkdown.render(text, allowed: allowed))
                    .font(.body)
                    .foregroundStyle(Theme.textSecondary)
                    .lineSpacing(4)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .fixedSize(horizontal: false, vertical: true)
        case .table(let header, let rows):
            TableBlockView(header: header, rows: rows, allowed: allowed)
        case .rule:
            Hairline(color: Theme.borderStrong)
                .padding(.vertical, 4)
        }
    }

    static func headingFont(_ level: Int) -> Font {
        switch level {
        case 1:
            return .title3.weight(.semibold)
        case 2:
            return .headline
        default:
            return .body.weight(.semibold)
        }
    }
}

/// Bullet, numbered and task lists (nested by indentation).
private struct ListBlockView: View {
    let items: [MarkdownListItem]
    let allowed: Set<String>?

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ForEach(items) { item in
                HStack(alignment: .firstTextBaseline, spacing: Theme.Space.xs) {
                    marker(for: item)
                        .frame(minWidth: 18, alignment: .trailing)
                    Text(InlineMarkdown.render(item.text, allowed: allowed))
                        .font(.body)
                        .foregroundStyle(Theme.text)
                        .lineSpacing(4)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .padding(.leading, CGFloat(item.level) * 18)
            }
        }
    }

    @ViewBuilder
    private func marker(for item: MarkdownListItem) -> some View {
        if let checked = item.checked {
            Image(systemName: checked ? "checkmark.square.fill" : "square")
                .font(.subheadline.weight(Theme.iconWeight))
                .foregroundStyle(checked ? Theme.accent : Theme.textTertiary)
        } else if let ordinal = item.ordinal {
            Text("\(ordinal).")
                .font(.body)
                .monospacedDigit()
                .foregroundStyle(Theme.textSecondary)
        } else {
            Text(verbatim: item.level == 0 ? "•" : "◦")
                .font(.body)
                .foregroundStyle(Theme.textSecondary)
        }
    }
}

/// A fenced code block: language label, Copy button, horizontally scrolling monospace text.
@MainActor
struct CodeBlockView: View {
    let language: String
    let code: String
    @State private var copied = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: Theme.Space.xs) {
                Text(language.isEmpty ? "code" : language.lowercased())
                    .font(Theme.Typeface.meta)
                    .foregroundStyle(Theme.textTertiary)
                    .lineLimit(1)
                Spacer(minLength: Theme.Space.xs)
                Button(action: copy) {
                    HStack(spacing: 4) {
                        Image(systemName: copied ? "checkmark" : "doc.on.doc")
                            .font(.caption.weight(Theme.iconWeight))
                        Text(verbatim: copied ? "Copied" : "Copy")
                            .font(.caption.weight(.medium))
                    }
                    .foregroundStyle(copied ? Theme.accent : Theme.textSecondary)
                    .padding(.horizontal, Theme.Space.xs)
                    .frame(minHeight: 44)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(Text(verbatim: copied ? "Copied" : "Copy code"))
            }
            .padding(.leading, Theme.Space.sm)
            .padding(.trailing, Theme.Space.xxs)

            Hairline()

            ScrollView(.horizontal, showsIndicators: false) {
                Text(displayCode)
                    .font(Theme.Typeface.code)
                    .foregroundStyle(Theme.text)
                    .lineSpacing(3)
                    .textSelection(.enabled)
                    .padding(Theme.Space.sm)
            }
        }
        .background(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .fill(Theme.codeBg)
        )
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .strokeBorder(Theme.border, lineWidth: 1)
        )
        .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
    }

    private var displayCode: String {
        var trimmed = code
        while trimmed.hasSuffix("\n") {
            trimmed.removeLast()
        }
        return trimmed.isEmpty ? " " : trimmed
    }

    private func copy() {
        UIPasteboard.general.string = displayCode
        Haptics.selection()
        copied = true
        Task { @MainActor in
            try? await Task.sleep(nanoseconds: 1_600_000_000)
            copied = false
        }
    }
}

/// A simple GFM table: hairline grid, bold header row, horizontally scrollable.
private struct TableBlockView: View {
    let header: [String]
    let rows: [[String]]
    let allowed: Set<String>?

    var body: some View {
        let widths = columnWidths()
        ScrollView(.horizontal, showsIndicators: false) {
            VStack(alignment: .leading, spacing: 0) {
                row(header, widths: widths, isHeader: true)
                    .background(Theme.surface)
                ForEach(rows.indices, id: \.self) { index in
                    Hairline()
                    row(rows[index], widths: widths, isHeader: false)
                }
            }
            .fixedSize(horizontal: true, vertical: false)
            .overlay(
                RoundedRectangle(cornerRadius: Theme.Radius.row, style: .continuous)
                    .strokeBorder(Theme.border, lineWidth: 1)
            )
            .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.row, style: .continuous))
        }
    }

    private func row(_ cells: [String], widths: [CGFloat], isHeader: Bool) -> some View {
        HStack(alignment: .top, spacing: 0) {
            ForEach(widths.indices, id: \.self) { column in
                Text(InlineMarkdown.render(column < cells.count ? cells[column] : "", allowed: allowed))
                    .font(isHeader ? .subheadline.weight(.semibold) : .subheadline)
                    .foregroundStyle(Theme.text)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, Theme.Space.sm)
                    .padding(.vertical, Theme.Space.xs)
                    .frame(width: widths[column], alignment: .leading)
            }
        }
    }

    /// Column widths estimated from the longest cell (no live measuring), 80–260 pt.
    private func columnWidths() -> [CGFloat] {
        let count = max(header.count, rows.map { $0.count }.max() ?? 0)
        var widths: [CGFloat] = []
        for column in 0..<count {
            var longest = column < header.count ? header[column].count : 0
            for cells in rows where column < cells.count {
                longest = max(longest, cells[column].count)
            }
            widths.append(min(260, max(80, CGFloat(longest) * 8.5 + 24)))
        }
        return widths
    }
}
