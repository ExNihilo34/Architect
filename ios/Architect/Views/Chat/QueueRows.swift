import SwiftUI

/// Messages waiting to be sent (docs/API.md "Waiting messages"), as compact rows above the message
/// box: each with Send now and a menu with Edit and Remove. They are kept on the PC, so they are
/// the same on every device and survive a reload.
struct QueueRows: View {
    @Environment(AppModel.self) private var app
    let controller: ChatController
    @State private var editing: QueuedMessage? = nil
    @State private var removing: QueuedMessage? = nil

    /// Rows shown before the list scrolls.
    private static let visibleRows = 3

    var body: some View {
        let items = controller.queue
        VStack(alignment: .leading, spacing: Theme.Space.xxs) {
            Text(QueueText.label(count: items.count, generating: controller.isGenerating))
                .font(.caption)
                .foregroundStyle(Theme.textTertiary)
                .lineLimit(2)
                .padding(.horizontal, Theme.Space.xs)
            if items.count > QueueRows.visibleRows {
                ScrollView {
                    rows(items)
                }
                .frame(height: CGFloat(QueueRows.visibleRows) * 46 + 22)
            } else {
                rows(items)
            }
        }
        .padding(.horizontal, Theme.Space.xxs)
        .accessibilityElement(children: .contain)
        .accessibilityLabel(QueueText.region)
        .sheet(item: $editing) { item in
            QueueEditSheet(controller: controller, item: item)
                .environment(app)
        }
        .confirmationDialog("Remove this waiting message?", isPresented: removeBinding, titleVisibility: .visible, presenting: removing) { item in
            Button(QueueText.remove, role: .destructive) {
                Task { @MainActor in await controller.removeQueued(item) }
            }
            Button("Cancel", role: .cancel) {}
        } message: { item in
            Text(verbatim: QueueText.preview(item))
        }
    }

    private var removeBinding: Binding<Bool> {
        Binding(
            get: { removing != nil },
            set: { shown in
                if !shown { removing = nil }
            }
        )
    }

    private func rows(_ items: [QueuedMessage]) -> some View {
        VStack(spacing: Theme.Space.xxs) {
            ForEach(items) { item in
                QueueRow(
                    item: item,
                    generating: controller.isGenerating,
                    blocked: app.screenActive,
                    sendNow: { Task { @MainActor in await controller.sendQueuedNow(item) } },
                    edit: { editing = item },
                    remove: { removing = item }
                )
            }
        }
    }
}

/// One waiting message: its first line (plain text), Send now, and a menu with Edit and Remove.
private struct QueueRow: View {
    let item: QueuedMessage
    let generating: Bool
    /// Architect is controlling the PC: nothing can be sent now.
    let blocked: Bool
    var sendNow: () -> Void
    var edit: () -> Void
    var remove: () -> Void

    var body: some View {
        HStack(spacing: Theme.Space.xxs) {
            if !item.images.isEmpty {
                Image(systemName: "photo")
                    .font(.caption.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.textTertiary)
                    .accessibilityHidden(true)
            }
            Text(verbatim: QueueText.preview(item))
                .font(.subheadline)
                .foregroundStyle(Theme.textSecondary)
                .lineLimit(1)
                .truncationMode(.tail)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button(action: sendNow) {
                Text(QueueText.sendNow)
                    .font(.footnote.weight(.medium))
                    .foregroundStyle(blocked ? Theme.textTertiary : Theme.text)
                    .padding(.horizontal, Theme.Space.xs)
                    .frame(minHeight: 28)
                    .background(
                        RoundedRectangle(cornerRadius: Theme.Radius.small, style: .continuous)
                            .fill(Theme.surfaceRaised)
                    )
                    .frame(minHeight: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(blocked)
            .accessibilityHint(generating ? QueueText.sendNowHint : QueueText.sendNowIdleHint)
            Menu {
                Button(action: edit) {
                    Label(QueueText.edit, systemImage: "pencil")
                }
                Button(role: .destructive, action: remove) {
                    Label(QueueText.remove, systemImage: "trash")
                }
            } label: {
                Image(systemName: "ellipsis")
                    .font(.subheadline.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.textSecondary)
                    .frame(width: 36, height: 44)
                    .contentShape(Rectangle())
            }
            .accessibilityLabel("More for this waiting message")
        }
        .padding(.leading, Theme.Space.sm)
        .padding(.trailing, Theme.Space.xxs)
        .frame(minHeight: 44)
        .background(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .fill(Theme.surface)
        )
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .strokeBorder(Theme.border, lineWidth: 1)
        )
        .accessibilityElement(children: .combine)
        .accessibilityLabel(Text(verbatim: "Waiting: \(QueueText.preview(item))"))
        .accessibilityAction(named: Text(QueueText.sendNow)) { if !blocked { sendNow() } }
        .accessibilityAction(named: Text(QueueText.edit)) { edit() }
        .accessibilityAction(named: Text(QueueText.remove)) { remove() }
    }
}

/// Changes the text of a waiting message.
private struct QueueEditSheet: View {
    @Environment(\.dismiss) private var dismiss
    let controller: ChatController
    let item: QueuedMessage
    @State private var text = ""
    @State private var saving = false
    @FocusState private var focused: Bool

    private var canSave: Bool {
        !saving && !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && text != item.content
    }

    var body: some View {
        NavigationStack {
            TextEditor(text: $text)
                .font(.body)
                .foregroundStyle(Theme.text)
                .tint(Theme.accent)
                .scrollContentBackground(.hidden)
                .padding(Theme.Space.sm)
                .background(
                    RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                        .fill(Theme.surface)
                )
                .padding(Theme.Space.md)
                .focused($focused)
                .accessibilityLabel("Message")
                .navigationTitle(QueueText.editTitle)
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .cancellationAction) {
                        Button("Cancel") { dismiss() }
                    }
                    ToolbarItem(placement: .confirmationAction) {
                        Button("Save") { save() }
                            .fontWeight(.semibold)
                            .disabled(!canSave)
                    }
                }
                .toolbarBackground(Theme.bg, for: .navigationBar)
                .toolbarBackground(.visible, for: .navigationBar)
                .background(Theme.bg)
        }
        .presentationDetents([.medium, .large])
        .presentationBackground(Theme.bg)
        .presentationCornerRadius(Theme.Radius.dialog)
        .onAppear {
            text = item.content
            focused = true
        }
    }

    private func save() {
        guard canSave else { return }
        saving = true
        let content = text
        Task { @MainActor in
            let done = await controller.editQueued(item, content: content)
            saving = false
            if done {
                dismiss()
            }
        }
    }
}

/// While a reply is being written and something is typed: puts the message in the chat's queue.
struct QueueButton: View {
    let controller: ChatController

    var body: some View {
        Button {
            Task { @MainActor in await controller.send() }
        } label: {
            ZStack {
                Circle().fill(controller.canSend ? Theme.accent : Theme.active)
                Image(systemName: "arrow.up")
                    .font(.system(size: 15, weight: Theme.iconWeight))
                    .foregroundStyle(controller.canSend ? Theme.onAccent : Theme.textTertiary)
            }
            .frame(width: 32, height: 32)
            .frame(width: 44, height: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!controller.canSend)
        .accessibilityLabel(QueueText.queueButton)
    }
}
