import SwiftUI

/// The project's instructions: one text the model reads in every chat of the project.
struct ProjectInstructionsView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let projectId: String
    @State private var text = ""
    @State private var loaded = false
    @State private var saving = false
    @FocusState private var focused: Bool

    /// The instructions as the PC has them.
    private var saved: String? {
        guard let project = app.projects.project, project.id == projectId else { return nil }
        return project.instructions
    }

    private var canSave: Bool {
        loaded && !saving && saved != nil && text != saved
    }

    var body: some View {
        let warning = ProjectText.instructionsWarning(text, contextSize: app.status?.model.contextSize)
        VStack(alignment: .leading, spacing: Theme.Space.sm) {
            Text(ProjectText.instructionsHelp)
                .font(.footnote)
                .foregroundStyle(Theme.textSecondary)
                .fixedSize(horizontal: false, vertical: true)
            TextEditor(text: $text)
                .font(.body)
                .foregroundStyle(Theme.text)
                .tint(Theme.accent)
                .scrollContentBackground(.hidden)
                .padding(Theme.Space.xs)
                .background(
                    RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                        .fill(Theme.surface)
                )
                .overlay(
                    RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                        .strokeBorder(focused ? Theme.borderStrong : Theme.border, lineWidth: 1)
                )
                .focused($focused)
                .accessibilityLabel("Instructions")
            if !warning.isEmpty {
                Text(warning)
                    .font(.footnote)
                    .foregroundStyle(Theme.warning)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(Theme.Space.md)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .background(Theme.bg)
        .navigationTitle("Instructions")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button("Save") { save() }
                    .fontWeight(.semibold)
                    .disabled(!canSave)
            }
        }
        .toolbarBackground(Theme.bg, for: .navigationBar)
        .toolbarBackground(.visible, for: .navigationBar)
        .onAppear {
            if !loaded, let saved {
                text = saved
                loaded = true
            }
            if saved == nil {
                // Opened straight from a link: fetch the project first.
                app.projects.open(projectId)
            }
        }
        .onChange(of: saved) { _, value in
            if !loaded, let value {
                text = value
                loaded = true
            }
        }
    }

    private func save() {
        guard canSave else { return }
        saving = true
        let projects = app.projects
        let value = text
        Task { @MainActor in
            let kept = await projects.setInstructions(value)
            saving = false
            if kept {
                Haptics.success()
                dismiss()
            }
        }
    }
}
