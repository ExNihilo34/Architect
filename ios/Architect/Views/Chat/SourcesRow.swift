import SwiftUI

/// The Sources row under a reply that used the web or project files (design 1.1, "Sources"):
/// numbered chips in one row that scrolls sideways, then `+n results`. A web chip opens its page in
/// the browser (only http and https, checked by `StepMerge.webURL`); a file chip opens the file's
/// text. Titles and names are the PC's (or a web page's) text and drawn as plain text.
struct SourcesRow: View {
    let sources: [Source]
    /// The project of the chat ("" = none): a file chip opens a file of this project.
    let projectId: String
    /// "+n results": opens the work row, where every source is listed.
    var onMore: () -> Void
    @Environment(AppModel.self) private var app
    @Environment(\.openURL) private var openURL

    var body: some View {
        let plan = StepMerge.chipPlan(sources)
        VStack(alignment: .leading, spacing: 6) {
            Text("Sources")
                .font(.caption.weight(.medium))
                .foregroundStyle(Theme.textTertiary)
                .accessibilityAddTraits(.isHeader)
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: Theme.Space.xs) {
                    ForEach(plan.chips) { source in
                        chip(source)
                    }
                    if plan.more > 0 {
                        Button(action: onMore) {
                            Text(verbatim: StepMerge.moreLabel(plan.more))
                                .font(.footnote)
                                .foregroundStyle(Theme.textTertiary)
                                .padding(.horizontal, Theme.Space.xs)
                                .frame(height: 28)
                                .frame(minHeight: 44)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityHint("Shows all sources")
                    }
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Sources")
    }

    /// A chip's name, at most about 180 pt wide.
    static func short(_ name: String) -> String {
        name.count > 28 ? String(name.prefix(27)).trimmingCharacters(in: .whitespaces) + "…" : name
    }

    private func canOpen(_ source: Source) -> Bool {
        if StepMerge.webURL(source) != nil { return true }
        return source.kind == "file" && !source.fileId.isEmpty && !projectId.isEmpty && app.hasProjects
    }

    private func open(_ source: Source) {
        if let url = StepMerge.webURL(source) {
            openURL(url)
        } else if source.kind == "file" {
            let title = source.title.trimmingCharacters(in: .whitespacesAndNewlines)
            app.viewFile(projectId: projectId, fileId: source.fileId, name: title.isEmpty ? "File" : title)
        }
    }

    @ViewBuilder
    private func chip(_ source: Source) -> some View {
        let name = StepMerge.sourceName(source)
        let spoken = "Source \(source.n): \(name)"
        let face = HStack(spacing: 6) {
            Text(verbatim: "\(source.n)")
                .font(Theme.Typeface.meta)
                .foregroundStyle(Theme.textTertiary)
            // (Cut by length: in a row that scrolls sideways a width limit doesn't truncate.)
            Text(verbatim: SourcesRow.short(name))
                .font(.footnote)
                .foregroundStyle(Theme.textSecondary)
                .lineLimit(1)
        }
        .padding(.horizontal, 10)
        .frame(height: 28)
        .background(
            RoundedRectangle(cornerRadius: Theme.Radius.row, style: .continuous)
                .fill(Theme.surface)
        )
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.row, style: .continuous)
                .strokeBorder(Theme.border, lineWidth: 1)
        )
        if canOpen(source) {
            Button {
                open(source)
            } label: {
                face
                    // A 44 pt touch area around the 28 pt chip.
                    .frame(minHeight: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(Text(verbatim: spoken))
            .accessibilityHint(source.kind == "file" ? "Shows the text of this file" : "Opens the page in your browser")
        } else {
            face
                .frame(minHeight: 44)
                .accessibilityElement(children: .ignore)
                .accessibilityLabel(Text(verbatim: spoken))
        }
    }
}

/// The quiet lines under a reply ("Web search was skipped: …"): the PC's words, plain text, no
/// icon, no alert.
struct NoticeLines: View {
    let notices: [String]

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.xxs) {
            ForEach(notices.indices, id: \.self) { index in
                Text(verbatim: notices[index])
                    .font(.footnote)
                    .foregroundStyle(Theme.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}
