import SwiftUI

/// After a thumbs up or down on a reply (Architect 2.2): what went wrong (reasons to pick and a
/// note), or what was good (a note). Architect learns from it, on the PC. The same as the web app's
/// feedback panel (architect/web/assets/ui/chat.js, openFeedback).
///
/// A thumbs up is saved before this opens, so Skip only closes it. A thumbs down is saved when the
/// sheet is answered: Send with what was picked, Skip without words. Swiping it away saves nothing.
struct FeedbackSheet: View {
    @Environment(\.dismiss) private var dismiss
    /// "up" or "down"
    let value: String
    let skip: () -> Void
    let save: (_ reasons: [String], _ note: String) -> Void
    @State private var picked: Set<String> = []
    @State private var note = ""
    @FocusState private var noteFocused: Bool

    private var down: Bool { value == "down" }
    private var wrote: Bool { !note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: Theme.Space.md) {
                    if down {
                        FlowLayout(spacing: Theme.Space.xs) {
                            ForEach(MessageRules.reasons, id: \.self) { reason in
                                ReasonChip(title: reason, on: picked.contains(reason)) {
                                    Haptics.selection()
                                    if picked.contains(reason) {
                                        picked.remove(reason)
                                    } else {
                                        picked.insert(reason)
                                    }
                                }
                            }
                        }
                        .accessibilityElement(children: .contain)
                        .accessibilityLabel("Reasons")
                    }
                    TextField(
                        "Note",
                        text: $note,
                        prompt: Text(down ? MessageRules.Words.downPlaceholder : MessageRules.Words.upPlaceholder)
                            .foregroundColor(Theme.textTertiary),
                        axis: .vertical
                    )
                    .font(.body)
                    .foregroundStyle(Theme.text)
                    .tint(Theme.accent)
                    .lineLimit(3...8)
                    .focused($noteFocused)
                    .padding(.horizontal, Theme.Space.sm)
                    .padding(.vertical, 10)
                    .background(
                        RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                            .fill(Theme.surface)
                    )
                    .overlay(
                        RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                            .strokeBorder(noteFocused ? Theme.borderStrong : Theme.border, lineWidth: 1)
                    )
                    .onChange(of: note) { _, text in
                        if text.count > MessageRules.maxNote {
                            note = String(text.prefix(MessageRules.maxNote))
                        }
                    }
                    .accessibilityLabel(down ? MessageRules.Words.downPlaceholder : MessageRules.Words.upPlaceholder)
                    Label {
                        Text(MessageRules.Words.learns)
                    } icon: {
                        Image(systemName: "lock")
                    }
                    .font(.footnote)
                    .foregroundStyle(Theme.textTertiary)
                }
                .padding(Theme.Space.md)
            }
            .scrollDismissesKeyboard(.interactively)
            .background(Theme.bg)
            .navigationTitle(down ? MessageRules.Words.downTitle : MessageRules.Words.upTitle)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(MessageRules.Words.skip) {
                        skip()
                        dismiss()
                    }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(down ? MessageRules.Words.sendFeedback : MessageRules.Words.save) {
                        save(MessageRules.reasons.filter { picked.contains($0) }, note)
                        dismiss()
                    }
                    .fontWeight(.semibold)
                    // A thumbs up is saved already: Save is for a note.
                    .disabled(!down && !wrote)
                }
            }
            .toolbarBackground(Theme.bg, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
        }
        .onAppear {
            if !down {
                noteFocused = true
            }
        }
        .presentationDetents([.medium, .large])
        .presentationDragIndicator(.visible)
        .presentationBackground(Theme.bg)
        .presentationCornerRadius(Theme.Radius.dialog)
    }
}

/// A reason to pick: a rounded chip that is filled while picked.
private struct ReasonChip: View {
    let title: String
    let on: Bool
    let toggle: () -> Void

    var body: some View {
        Button(action: toggle) {
            HStack(spacing: 6) {
                if on {
                    Image(systemName: "checkmark")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(Theme.accent)
                }
                Text(title)
                    .font(.subheadline)
                    .foregroundStyle(on ? Theme.text : Theme.textSecondary)
                    .lineLimit(1)
            }
            .padding(.horizontal, Theme.Space.sm)
            .frame(minHeight: 34)
            .background(
                Capsule().fill(on ? Theme.accentSubtle : Theme.surface)
            )
            .overlay(
                Capsule().strokeBorder(on ? Theme.accent.opacity(0.55) : Theme.border, lineWidth: 1)
            )
            // 34 pt chip, 44 pt touch area.
            .padding(.vertical, 5)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(on ? .isSelected : [])
    }
}

/// Lays its views out in rows, left to right, starting a new row when one is full.
struct FlowLayout: Layout {
    var spacing: CGFloat = 8
    var rowSpacing: CGFloat = 0

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let width = proposal.width ?? .infinity
        let rows = arrange(subviews, width: width)
        let height = rows.reduce(0) { $0 + $1.height } + CGFloat(max(0, rows.count - 1)) * rowSpacing
        let used = rows.map(\.width).max() ?? 0
        return CGSize(width: proposal.width ?? used, height: height)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        var y = bounds.minY
        for row in arrange(subviews, width: bounds.width) {
            var x = bounds.minX
            for index in row.indices {
                let size = subviews[index].sizeThatFits(.unspecified)
                subviews[index].place(at: CGPoint(x: x, y: y), proposal: ProposedViewSize(size))
                x += size.width + spacing
            }
            y += row.height + rowSpacing
        }
    }

    private struct Row {
        var indices: [Int] = []
        var width: CGFloat = 0
        var height: CGFloat = 0
    }

    private func arrange(_ subviews: Subviews, width: CGFloat) -> [Row] {
        var rows: [Row] = []
        var row = Row()
        for index in subviews.indices {
            let size = subviews[index].sizeThatFits(.unspecified)
            let needed = row.indices.isEmpty ? size.width : row.width + spacing + size.width
            if !row.indices.isEmpty && needed > width {
                rows.append(row)
                row = Row()
            }
            row.width = row.indices.isEmpty ? size.width : row.width + spacing + size.width
            row.height = max(row.height, size.height)
            row.indices.append(index)
        }
        if !row.indices.isEmpty {
            rows.append(row)
        }
        return rows
    }
}
