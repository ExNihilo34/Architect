import SwiftUI

/// "Move chat": into one of the projects, into a new one, or out of its project.
struct MoveChatSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let ref: ChatRef
    @State private var query = ""
    @State private var creating = false

    /// The project the chat is in now ("" = none).
    private var currentProject: String {
        if app.chat.chatId == ref.id {
            return app.chat.projectId
        }
        return app.chats.first(where: { $0.id == ref.id })?.projectId ?? ""
    }

    var body: some View {
        let filtered = ProjectText.filter(app.projects.list, query: query)
        let current = currentProject
        NavigationStack {
            List {
                if !filtered.isEmpty {
                    Section {
                        ForEach(filtered) { project in
                            Button {
                                move(to: project.id)
                            } label: {
                                row(project.displayName, icon: "folder", selected: project.id == current)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                    .listRowBackground(Theme.surface)
                } else if !query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    Text(verbatim: ProjectText.noMatch(query.trimmingCharacters(in: .whitespacesAndNewlines)))
                        .font(.subheadline)
                        .foregroundStyle(Theme.textTertiary)
                        .listRowBackground(Color.clear)
                }
                Section {
                    Button {
                        creating = true
                    } label: {
                        row("New project…", icon: "folder.badge.plus", selected: false)
                    }
                    .buttonStyle(.plain)
                    Button {
                        move(to: "")
                    } label: {
                        row("No project", icon: "tray", selected: current.isEmpty)
                    }
                    .buttonStyle(.plain)
                }
                .listRowBackground(Theme.surface)
            }
            .listStyle(.insetGrouped)
            .scrollContentBackground(.hidden)
            .searchable(text: $query, placement: .navigationBarDrawer(displayMode: .automatic), prompt: "Search projects")
            .navigationTitle("Move chat")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
            }
            .toolbarBackground(Theme.bg, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
            .background(Theme.bg)
            .sheet(isPresented: $creating) {
                NewProjectSheet { created in
                    move(to: created.id)
                }
                .environment(app)
            }
        }
        .tint(Theme.accent)
        .modifier(ToastHost())
        .presentationDetents([.medium, .large])
        .presentationBackground(Theme.bg)
        .presentationCornerRadius(Theme.Radius.dialog)
        .task {
            await app.projects.refreshList()
        }
    }

    private func row(_ title: String, icon: String, selected: Bool) -> some View {
        HStack(spacing: Theme.Space.sm) {
            Image(systemName: icon)
                .font(.body.weight(Theme.iconWeight))
                .foregroundStyle(Theme.textSecondary)
                .frame(width: 24)
            Text(verbatim: title)
                .font(.body)
                .foregroundStyle(Theme.text)
                .lineLimit(1)
            Spacer(minLength: Theme.Space.xs)
            if selected {
                Image(systemName: "checkmark")
                    .font(.body.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.accent)
                    .accessibilityLabel("Current")
            }
        }
        .frame(minHeight: 44)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(selected ? [.isSelected] : [])
    }

    private func move(to projectId: String) {
        let id = ref.id
        let target = app
        let unchanged = projectId == currentProject
        // Closing the sheet (and any sheet on it).
        target.moving = nil
        if unchanged { return }
        Task { @MainActor in await target.moveChat(id, to: projectId) }
    }
}
