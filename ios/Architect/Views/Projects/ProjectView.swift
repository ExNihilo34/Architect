import SwiftUI
import UniformTypeIdentifiers

/// One project as a grouped list (design 1.3, phone layout): its description, a way to start a
/// chat in it, its chats, then Instructions and Files. The project is fetched again every second
/// while a file is being read.
struct ProjectView: View {
    @Environment(AppModel.self) private var app
    let projectId: String
    @State private var renaming = false
    @State private var renameText = ""
    @State private var deleting: ProjectSummary? = nil
    @State private var importing = false
    @State private var removingFile: ProjectFile? = nil

    private var projects: ProjectsModel { app.projects }

    /// The project, once the one on screen has been fetched.
    private var project: Project? {
        guard let current = projects.project, current.id == projectId else { return nil }
        return current
    }

    private var summary: ProjectSummary? {
        projects.list.first { $0.id == projectId }
    }

    private var title: String {
        project?.displayName ?? summary?.displayName ?? "Project"
    }

    private var isGone: Bool { projects.isGone && projects.openId == projectId }

    var body: some View {
        content
            .navigationTitle(title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                if let project, !isGone {
                    ToolbarItemGroup(placement: .primaryAction) {
                        Menu {
                            projectMenu(project)
                        } label: {
                            Image(systemName: "ellipsis.circle")
                                .fontWeight(Theme.iconWeight)
                        }
                        .accessibilityLabel("Project options")
                        Button {
                            app.newChatFromProjects(inProject: projectId)
                        } label: {
                            Image(systemName: "square.and.pencil")
                                .fontWeight(Theme.iconWeight)
                        }
                        .accessibilityLabel("New chat in this project")
                    }
                }
            }
            .toolbarBackground(Theme.bg, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
            .background(Theme.bg)
            .onAppear {
                projects.open(projectId)
            }
            .onDisappear {
                projects.close(projectId)
            }
            .alert("Rename project", isPresented: $renaming) {
                TextField("Name", text: $renameText)
                Button("Cancel", role: .cancel) {}
                Button("Save") {
                    rename()
                }
            }
            .modifier(ProjectDeleteDialog(project: $deleting))
            .fileImporter(isPresented: $importing, allowedContentTypes: [.data], allowsMultipleSelection: true) { result in
                switch result {
                case .success(let urls):
                    projects.addFiles(urls, to: projectId)
                case .failure(let error):
                    app.report(error)
                }
            }
            .confirmationDialog(removeTitle, isPresented: removeBinding, titleVisibility: .visible, presenting: removingFile) { file in
                Button("Remove", role: .destructive) {
                    Task { @MainActor in await projects.deleteFile(file) }
                }
                Button("Cancel", role: .cancel) {}
            }
    }

    // MARK: States

    @ViewBuilder
    private var content: some View {
        if isGone {
            VStack(spacing: Theme.Space.md) {
                Image(systemName: "folder.badge.questionmark")
                    .font(.largeTitle.weight(.light))
                    .foregroundStyle(Theme.textTertiary)
                    .accessibilityHidden(true)
                Text(ProjectText.gone)
                    .font(.body)
                    .foregroundStyle(Theme.textSecondary)
                    .multilineTextAlignment(.center)
                Button("Back to Projects") {
                    app.projectsPath.removeAll()
                }
                .buttonStyle(.bordered)
            }
            .padding(Theme.Space.xl)
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if let project {
            List {
                overview(project)
                threadsSection
                chatsSection
                instructionsSection(project)
                ProjectFilesSection(project: project, onAdd: { importing = true }, onRemove: { removingFile = $0 })
            }
            .listStyle(.insetGrouped)
            .scrollContentBackground(.hidden)
            .refreshable {
                await projects.load()
                await app.refreshChats()
            }
        } else if let error = projects.loadError, projects.openId == projectId {
            ContentUnavailableView {
                Label("Couldn't open this project", systemImage: "exclamationmark.triangle")
            } description: {
                Text(error)
            } actions: {
                Button("Try again") {
                    Task { @MainActor in await projects.load() }
                }
                .buttonStyle(.bordered)
            }
        } else {
            ProjectSkeleton()
        }
    }

    // MARK: Sections

    @ViewBuilder
    private func overview(_ project: Project) -> some View {
        let description = project.description.trimmingCharacters(in: .whitespacesAndNewlines)
        Section {
            if !description.isEmpty {
                Text(verbatim: description)
                    .font(.subheadline)
                    .foregroundStyle(Theme.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Button {
                app.newChatFromProjects(inProject: projectId)
            } label: {
                HStack(spacing: Theme.Space.sm) {
                    Text(ProjectText.placeholder)
                        .font(.body)
                        .foregroundStyle(Theme.textTertiary)
                    Spacer(minLength: Theme.Space.xs)
                    Image(systemName: "square.and.pencil")
                        .font(.body.weight(Theme.iconWeight))
                        .foregroundStyle(Theme.accent)
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("New chat in this project")
        }
        .listRowBackground(Theme.surface)
    }

    /// The project's own chat and its threads (Architect 2.1): shown when the PC has any.
    @ViewBuilder
    private var threadsSection: some View {
        let all = projects.chats(of: projectId)
        let own = all.filter { $0.kind == "project-chat" }
        let threads = all.filter { $0.kind == "thread" }
        if !own.isEmpty || !threads.isEmpty {
            Section {
                ForEach(own + threads) { chat in
                    Button {
                        app.openChatFromProjects(chat.id)
                    } label: {
                        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.sm) {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(chat.kind == "project-chat" ? "Project chat" : chat.displayTitle)
                                    .font(.body)
                                    .foregroundStyle(Theme.text)
                                    .lineLimit(1)
                                let state = chat.kind == "thread" ? ThreadRecord.label(chat.threadState) : "Starts threads and gets their reports"
                                if !state.isEmpty {
                                    Text(verbatim: state)
                                        .font(.footnote)
                                        .foregroundStyle(chat.threadState == "waiting" || chat.threadState == "review" ? Theme.accent : Theme.textSecondary)
                                        .lineLimit(1)
                                }
                            }
                            Spacer(minLength: Theme.Space.xs)
                            if chat.generating {
                                PulsingDot(color: Theme.accent, size: 6)
                                    .accessibilityLabel("Writing a reply")
                            }
                        }
                    }
                    .buttonStyle(.plain)
                }
            } header: {
                Text("Project chat and threads")
            }
            .listRowBackground(Theme.surface)
        }
    }

    @ViewBuilder
    private var chatsSection: some View {
        let chats = projects.chats(of: projectId).filter { $0.isPlain }
        Section {
            if chats.isEmpty {
                Text(ProjectText.noChats)
                    .font(.subheadline)
                    .foregroundStyle(Theme.textTertiary)
            } else {
                ForEach(chats) { chat in
                    Button {
                        app.openChatFromProjects(chat.id)
                    } label: {
                        ProjectChatRow(chat: chat)
                    }
                    .buttonStyle(.plain)
                }
            }
        } header: {
            Text("Chats")
        }
        .listRowBackground(Theme.surface)
    }

    @ViewBuilder
    private func instructionsSection(_ project: Project) -> some View {
        let preview = ProjectText.instructionsPreview(project.instructions)
        Section {
            NavigationLink(value: ProjectRoute.instructions(projectId)) {
                VStack(alignment: .leading, spacing: 4) {
                    if preview.isEmpty {
                        Text(ProjectText.addInstructions)
                            .font(.body)
                            .foregroundStyle(Theme.accent)
                        Text(ProjectText.instructionsHelp)
                            .font(.footnote)
                            .foregroundStyle(Theme.textSecondary)
                            .fixedSize(horizontal: false, vertical: true)
                    } else {
                        Text(verbatim: preview)
                            .font(.subheadline)
                            .foregroundStyle(Theme.textSecondary)
                            .lineLimit(4)
                    }
                }
                .padding(.vertical, 4)
            }
        } header: {
            Text("Instructions")
        }
        .listRowBackground(Theme.surface)
    }

    @ViewBuilder
    private func projectMenu(_ project: Project) -> some View {
        Button {
            let starred = project.starred
            Task { @MainActor in await projects.patch(projectId, ProjectPatch(starred: !starred)) }
        } label: {
            Label(Format.starTitle(project.starred), systemImage: Format.starIcon(project.starred))
        }
        Button {
            renameText = project.name
            renaming = true
        } label: {
            Label("Rename", systemImage: "pencil")
        }
        Divider()
        Button(role: .destructive) {
            deleting = summary ?? ProjectSummary(project: project)
        } label: {
            Label("Delete", systemImage: "trash")
        }
    }

    // MARK: Actions

    private func rename() {
        let name = renameText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty, name != project?.name else { return }
        let projects = self.projects
        let id = projectId
        Task { @MainActor in
            await projects.patch(id, ProjectPatch(name: name))
        }
    }

    private var removeTitle: Text {
        Text(verbatim: "Remove \u{201C}\(removingFile?.displayName ?? "File")\u{201D} from this project?")
    }

    private var removeBinding: Binding<Bool> {
        Binding(
            get: { removingFile != nil },
            set: { shown in
                if !shown { removingFile = nil }
            }
        )
    }
}

/// A chat of the project: its title, a short preview and when it last changed.
private struct ProjectChatRow: View {
    let chat: ChatSummary

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.sm) {
            VStack(alignment: .leading, spacing: 2) {
                Text(chat.displayTitle)
                    .font(.body)
                    .foregroundStyle(Theme.text)
                    .lineLimit(1)
                let preview = chat.preview.trimmingCharacters(in: .whitespacesAndNewlines)
                if !preview.isEmpty {
                    Text(verbatim: preview)
                        .font(.footnote)
                        .foregroundStyle(Theme.textSecondary)
                        .lineLimit(1)
                }
            }
            Spacer(minLength: Theme.Space.xs)
            if chat.generating {
                PulsingDot(color: Theme.accent, size: 6)
                    .accessibilityLabel("Writing a reply")
            } else if let updated = chat.updatedAt {
                Text(updated.formatted(.relative(presentation: .named)))
                    .font(Theme.Typeface.meta)
                    .foregroundStyle(Theme.textTertiary)
                    .lineLimit(1)
            }
        }
        .frame(minHeight: 44)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
    }
}

/// The project screen while it loads: two cards and three chat rows.
private struct ProjectSkeleton: View {
    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.lg) {
            ForEach(0..<2, id: \.self) { _ in
                VStack(alignment: .leading, spacing: 8) {
                    SkeletonBar(width: 120, height: 14)
                    SkeletonBar(height: 10)
                    SkeletonBar(width: 200, height: 10)
                }
                .padding(Theme.Space.md)
                .background(
                    RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                        .strokeBorder(Theme.border, lineWidth: 1)
                )
            }
            ForEach(0..<3, id: \.self) { index in
                SkeletonBar(width: CGFloat(160 + (index * 41) % 80), height: 12)
                    .padding(.horizontal, Theme.Space.md)
            }
            Spacer(minLength: 0)
        }
        .padding(Theme.Space.md)
        .accessibilityElement()
        .accessibilityLabel("Loading project")
    }
}
