import SwiftUI

/// The Thinking button of the message box, next to the model button (PCs that list "effort"):
/// how much the model thinks before it answers in this chat. Greyed, with the reason in its sheet,
/// when the model can't think.
struct EffortButton: View {
    @Environment(AppModel.self) private var app
    let controller: ChatController
    @State private var showSheet = false
    @State private var chooseModel = false

    var body: some View {
        let offer = app.effortOffer
        let level = controller.shownEffort
        let word = Effort.label(level)
        let spoken: String = offer.canThink ? "Thinking: \(word). Change" : "Thinking. \(Effort.noThinking)"
        Button {
            showSheet = true
        } label: {
            HStack(spacing: 4) {
                Image(systemName: "brain")
                    .font(.footnote.weight(Theme.iconWeight))
                if offer.canThink {
                    Text(word)
                        .font(.footnote.weight(.medium))
                        .lineLimit(1)
                        .fixedSize()
                }
            }
            .foregroundStyle(color(offer: offer, level: level))
            .padding(.horizontal, 6)
            .frame(minWidth: 44, minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(spoken)
        .sheet(isPresented: $showSheet, onDismiss: {
            if chooseModel {
                chooseModel = false
                app.showModelPicker = true
            }
        }) {
            EffortSheet(controller: controller, chooseModel: $chooseModel)
                .environment(app)
        }
    }

    private func color(offer: Effort.Offer, level: String) -> Color {
        if !offer.canThink { return Theme.textTertiary }
        return level == "auto" ? Theme.textSecondary : Theme.accent
    }
}

/// The levels for this chat: Auto, Off, Low, Medium, High (those the model offers), each with one
/// line of help. When the model can't think: why, and "Choose a model".
private struct EffortSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let controller: ChatController
    @Binding var chooseModel: Bool

    var body: some View {
        let offer = app.effortOffer
        let current = controller.shownEffort
        NavigationStack {
            List {
                if offer.canThink {
                    Section {
                        ForEach(offer.levels, id: \.self) { level in
                            Button {
                                choose(level)
                            } label: {
                                HStack(spacing: Theme.Space.sm) {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(Effort.label(level))
                                            .font(.body)
                                            .foregroundStyle(Theme.text)
                                        Text(Effort.help(level))
                                            .font(.footnote)
                                            .foregroundStyle(Theme.textSecondary)
                                    }
                                    Spacer(minLength: Theme.Space.xs)
                                    if level == current {
                                        Image(systemName: "checkmark")
                                            .font(.body.weight(Theme.iconWeight))
                                            .foregroundStyle(Theme.accent)
                                    }
                                }
                                .frame(minHeight: 44)
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .accessibilityAddTraits(level == current ? [.isSelected] : [])
                        }
                    } footer: {
                        Text(Effort.footnote)
                            .font(.footnote)
                            .foregroundStyle(Theme.textTertiary)
                    }
                    .listRowBackground(Theme.surface)
                } else {
                    Section {
                        VStack(alignment: .leading, spacing: Theme.Space.xs) {
                            Text(Effort.noThinking)
                                .font(.body)
                                .foregroundStyle(Theme.textSecondary)
                                .fixedSize(horizontal: false, vertical: true)
                            Button {
                                chooseModel = true
                                dismiss()
                            } label: {
                                Text(Effort.chooseModel)
                                    .font(.body.weight(.medium))
                                    .foregroundStyle(Theme.accent)
                                    .frame(minHeight: 44)
                                    .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                        }
                        .padding(.vertical, 4)
                    }
                    .listRowBackground(Theme.surface)
                }
            }
            .listStyle(.insetGrouped)
            .scrollContentBackground(.hidden)
            .navigationTitle(Effort.title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                        .fontWeight(.semibold)
                }
            }
            .toolbarBackground(Theme.bg, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
        }
        .presentationDetents([.medium, .large])
        .presentationDragIndicator(.visible)
        .presentationBackground(Theme.bg)
        .presentationCornerRadius(Theme.Radius.dialog)
    }

    private func choose(_ level: String) {
        let changed = level != Effort.level(controller.effort)
        dismiss()
        if changed {
            Task { @MainActor in await controller.setEffort(level) }
        }
    }
}
