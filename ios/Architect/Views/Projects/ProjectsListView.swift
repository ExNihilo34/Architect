import SwiftUI

/// The Projects list: a search field, New project, then one card per project (name, description,
/// "5 files · 12 chats · 3 days ago"). Names and descriptions are drawn as plain text.
struct ProjectsListView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    @State private var query = ""
    @State private var creating = false
    @State private var renaming: ProjectSummary? = nil
    @State private var renameText = ""
    @State private var deleting: ProjectSummary? = nil

    private var projects: ProjectsModel { app.projects }

    var body: some View {
        content
            .navigationTitle("Projects")
            .navigationBarTitleDisplayMode(.inline)
            .searchable(text: $query, placement: .navigationBarDrawer(displayMode: .automatic), prompt: "Search projects")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") { dismiss() }
                }
                ToolbarItem(placement: .primaryAction) {
                    Button {
                        creating = true
                    } label: {
                        Image(systemName: "plus")
                            .fontWeight(Theme.iconWeight)
                    }
                    .accessibilityLabel("New project")
                }
            }
            .toolbarBackground(Theme.bg, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
            .background(Theme.bg)
            .task {
                await projects.refreshList()
            }
            .sheet(isPresented: $creating) {
                NewProjectSheet { created in
                    app.projectsPath.append(.project(created.id))
                }
                .environment(app)
            }
            .alert("Rename project", isPresented: renameBinding, presenting: renaming) { project in
                TextField("Name", text: $renameText)
                Button("Cancel", role: .cancel) {}
                Button("Save") {
                    rename(project)
                }
            }
            .modifier(ProjectDeleteDialog(project: $deleting))
    }

    // MARK: States

    @ViewBuilder
    private var content: some View {
        let filtered = ProjectText.filter(projects.list, query: query)
        if !projects.listLoaded {
            if let error = projects.listError {
                ContentUnavailableView {
                    Label("Couldn't load projects", systemImage: "exclamationmark.triangle")
                } description: {
                    Text(error)
                } actions: {
                    Button("Try again") {
                        Task { @MainActor in await projects.retryList() }
                    }
                    .buttonStyle(.bordered)
                }
            } else {
                ProjectsSkeleton()
            }
        } else if projects.list.isEmpty {
            ContentUnavailableView {
                Label("No projects yet", systemImage: "folder")
            } description: {
                Text(ProjectText.empty)
            } actions: {
                Button("New project") {
                    creating = true
                }
                .buttonStyle(.borderedProminent)
                .tint(Theme.accent)
                .foregroundStyle(Theme.onAccent)
            }
        } else if filtered.isEmpty {
            ContentUnavailableView {
                Label("No matches", systemImage: "magnifyingglass")
            } description: {
                Text(verbatim: ProjectText.noMatch(query.trimmingCharacters(in: .whitespacesAndNewlines)))
            }
        } else {
            List {
                ForEach(filtered) { project in
                    NavigationLink(value: ProjectRoute.project(project.id)) {
                        ProjectCard(project: project)
                    }
                    .listRowBackground(Theme.surface)
                    .swipeActions(edge: .leading, allowsFullSwipe: true) {
                        Button {
                            toggleStar(project)
                        } label: {
                            Label(Format.starTitle(project.starred), systemImage: Format.starIcon(project.starred))
                        }
                        .tint(Theme.textTertiary)
                    }
                    .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                        Button {
                            deleting = project
                        } label: {
                            Label("Delete", systemImage: "trash")
                        }
                        .tint(Theme.danger)
                        Button {
                            beginRename(project)
                        } label: {
                            Label("Rename", systemImage: "pencil")
                        }
                        .tint(Theme.textTertiary)
                    }
                    .contextMenu {
                        Button {
                            toggleStar(project)
                        } label: {
                            Label(Format.starTitle(project.starred), systemImage: Format.starIcon(project.starred))
                        }
                        Button {
                            beginRename(project)
                        } label: {
                            Label("Rename", systemImage: "pencil")
                        }
                        Button(role: .destructive) {
                            deleting = project
                        } label: {
                            Label("Delete", systemImage: "trash")
                        }
                    }
                }
            }
            .listStyle(.insetGrouped)
            .scrollContentBackground(.hidden)
            .refreshable {
                await app.refreshChats()
            }
        }
    }

    // MARK: Actions

    private var renameBinding: Binding<Bool> {
        Binding(
            get: { renaming != nil },
            set: { shown in
                if !shown { renaming = nil }
            }
        )
    }

    private func beginRename(_ project: ProjectSummary) {
        renameText = project.name
        renaming = project
    }

    private func rename(_ project: ProjectSummary) {
        let name = renameText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty, name != project.name else { return }
        let projects = self.projects
        Task { @MainActor in
            await projects.patch(project.id, ProjectPatch(name: name))
        }
    }

    private func toggleStar(_ project: ProjectSummary) {
        let projects = self.projects
        Haptics.selection()
        Task { @MainActor in
            await projects.patch(project.id, ProjectPatch(starred: !project.starred))
        }
    }
}

/// One project in the list.
private struct ProjectCard: View {
    let project: ProjectSummary

    private var ago: String {
        project.updatedAt.map { $0.formatted(.relative(presentation: .named)) } ?? ""
    }

    var body: some View {
        let description = project.description.trimmingCharacters(in: .whitespacesAndNewlines)
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Text(verbatim: project.displayName)
                    .font(.body.weight(.medium))
                    .foregroundStyle(Theme.text)
                    .lineLimit(1)
                if project.starred {
                    Image(systemName: "star.fill")
                        .font(.caption2)
                        .foregroundStyle(Theme.textTertiary)
                        .accessibilityLabel("Starred")
                }
            }
            if !description.isEmpty {
                Text(verbatim: description)
                    .font(.footnote)
                    .foregroundStyle(Theme.textSecondary)
                    .lineLimit(2)
            }
            Text(verbatim: ProjectText.metaLine(files: project.files, chats: project.chats, ago: ago))
                .font(Theme.Typeface.meta)
                .foregroundStyle(Theme.textTertiary)
                .lineLimit(1)
        }
        .padding(.vertical, 6)
        .accessibilityElement(children: .combine)
    }
}

/// Six placeholder cards while the list loads.
private struct ProjectsSkeleton: View {
    var body: some View {
        VStack(spacing: Theme.Space.sm) {
            ForEach(0..<6, id: \.self) { index in
                VStack(alignment: .leading, spacing: 8) {
                    SkeletonBar(width: CGFloat(120 + (index * 37) % 90), height: 14)
                    SkeletonBar(height: 10)
                    SkeletonBar(width: 160, height: 10)
                }
                .padding(Theme.Space.md)
                .background(
                    RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                        .strokeBorder(Theme.border, lineWidth: 1)
                )
            }
            Spacer(minLength: 0)
        }
        .padding(Theme.Space.md)
        .accessibilityElement()
        .accessibilityLabel("Loading projects")
    }
}
