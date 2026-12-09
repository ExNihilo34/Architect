import SwiftUI

/// Projects (PCs that list "projects"; design 1.3): the list, a project, its instructions and the
/// text of a file, in one sheet with its own navigation. Opening a chat closes the sheet.
struct ProjectsSheet: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        @Bindable var app = app
        NavigationStack(path: $app.projectsPath) {
            ProjectsListView()
                .navigationDestination(for: ProjectRoute.self) { route in
                    switch route {
                    case .project(let id):
                        ProjectView(projectId: id)
                    case .instructions(let id):
                        ProjectInstructionsView(projectId: id)
                    case .file(let file):
                        FileTextView(file: file)
                    }
                }
        }
        .tint(Theme.accent)
        .modifier(ToastHost())
        .presentationBackground(Theme.bg)
        .presentationCornerRadius(Theme.Radius.dialog)
    }
}

/// "New project": a name and an optional description (only for the person; the model doesn't
/// read it). `onCreated` runs after the sheet has been asked to close.
struct NewProjectSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    var onCreated: (Project) -> Void
    @State private var name = ""
    @State private var about = ""
    @State private var creating = false
    @FocusState private var nameFocused: Bool

    private var canCreate: Bool {
        !creating && !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("Name", text: $name)
                        .focused($nameFocused)
                        .submitLabel(.done)
                        .onSubmit(create)
                        .accessibilityLabel("Name")
                }
                .listRowBackground(Theme.surface)

                Section {
                    TextField(ProjectText.descriptionLabel, text: $about, axis: .vertical)
                        .lineLimit(2...5)
                } footer: {
                    Text(ProjectText.descriptionHelp)
                        .font(.footnote)
                        .foregroundStyle(Theme.textTertiary)
                }
                .listRowBackground(Theme.surface)
            }
            .scrollContentBackground(.hidden)
            .background(Theme.bg)
            .navigationTitle("New project")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Create") { create() }
                        .fontWeight(.semibold)
                        .disabled(!canCreate)
                }
            }
            .toolbarBackground(Theme.bg, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
        }
        .tint(Theme.accent)
        .modifier(ToastHost())
        .presentationDetents([.medium, .large])
        .presentationBackground(Theme.bg)
        .presentationCornerRadius(Theme.Radius.dialog)
        .onAppear {
            nameFocused = true
        }
    }

    private func create() {
        guard canCreate else { return }
        creating = true
        let projects = app.projects
        let chosenName = name
        let chosenAbout = about
        Task { @MainActor in
            let created = await projects.create(name: chosenName, description: chosenAbout)
            creating = false
            if let created {
                dismiss()
                onCreated(created)
            }
        }
    }
}

/// "Delete "{name}"?" for a project: its instructions and files go; its chats stay unless the
/// person chooses to delete them too. The delete waits 10 seconds behind Undo.
struct ProjectDeleteDialog: ViewModifier {
    @Environment(AppModel.self) private var app
    @Binding var project: ProjectSummary?

    private var isPresented: Binding<Bool> {
        Binding(
            get: { project != nil },
            set: { shown in
                if !shown { project = nil }
            }
        )
    }

    private var title: String {
        "Delete \u{201C}\(project?.displayName ?? "Project")\u{201D}?"
    }

    func body(content: Content) -> some View {
        content.confirmationDialog(Text(verbatim: title), isPresented: isPresented, titleVisibility: .visible, presenting: project) { project in
            let projects = app.projects
            if project.chats > 0 {
                Button("Delete project, keep its chats", role: .destructive) {
                    projects.delete(project, withChats: false)
                }
                Button(ProjectDeleteDialog.withChatsLabel(project.chats), role: .destructive) {
                    projects.delete(project, withChats: true)
                }
            } else {
                Button("Delete", role: .destructive) {
                    projects.delete(project, withChats: false)
                }
            }
            Button("Cancel", role: .cancel) {}
        } message: { project in
            Text(verbatim: "Its instructions and \(ProjectText.plural(project.files, "file")) will be deleted.")
        }
    }

    static func withChatsLabel(_ chats: Int) -> String {
        chats == 1 ? "Delete project and its chat" : "Delete project and its \(chats) chats"
    }
}
