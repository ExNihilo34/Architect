import SwiftUI

/// The chat list: New chat, search, Starred, then Recents grouped by date.
struct SidebarView: View {
    @Environment(AppModel.self) private var app
    var onNavigate: () -> Void
    /// iPhone: the list is a drawer that closes when a chat is chosen, so the search ends with it
    /// (on iPad the list stays next to the chat and keeps its search).
    var endsSearchOnNavigate = false
    @State private var query = ""
    @State private var isSearching = false

    var body: some View {
        List {
            newChatRow
            if app.hasProjects {
                projectsRow
            }
            listContent
        }
        .listStyle(.plain)
        .scrollContentBackground(.hidden)
        .background(Theme.sidebar)
        .environment(\.defaultMinListRowHeight, 28)
        .searchable(text: $query, isPresented: $isSearching, placement: .navigationBarDrawer(displayMode: .always), prompt: "Search chats")
        .refreshable {
            await app.refreshChats()
        }
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            // "New chat" is the first row of the list (and the chat screen has its own pencil).
            ToolbarItem(placement: .topBarLeading) {
                BrandLockup()
            }
        }
        .toolbarBackground(Theme.sidebar, for: .navigationBar)
        .toolbarBackground(.visible, for: .navigationBar)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            SidebarFooter()
        }
    }

    // MARK: Rows

    private var newChatRow: some View {
        Button {
            startNewChat()
        } label: {
            HStack(spacing: Theme.Space.sm) {
                Image(systemName: "plus.circle")
                    .font(.body.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.accent)
                Text("New chat")
                    .font(.subheadline.weight(.medium))
                    .foregroundStyle(Theme.text)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, Theme.Space.sm)
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .listRowInsets(EdgeInsets(top: 4, leading: Theme.Space.xs, bottom: 4, trailing: Theme.Space.xs))
        .listRowSeparator(.hidden)
        .listRowBackground(rowBackground(selected: app.chat.isEmpty))
    }

    /// Projects (PCs that list "projects"): opens the Projects sheet.
    private var projectsRow: some View {
        Button {
            app.openProjects()
            didNavigate()
        } label: {
            HStack(spacing: Theme.Space.sm) {
                Image(systemName: "folder")
                    .font(.body.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.textSecondary)
                Text("Projects")
                    .font(.subheadline.weight(.medium))
                    .foregroundStyle(Theme.text)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, Theme.Space.sm)
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .listRowInsets(EdgeInsets(top: 0, leading: Theme.Space.xs, bottom: 4, trailing: Theme.Space.xs))
        .listRowSeparator(.hidden)
        .listRowBackground(Color.clear)
    }

    @ViewBuilder
    private var listContent: some View {
        let sections = app.chatSections(matching: query)
        if !app.chatsLoaded {
            if let error = app.chatsError {
                VStack(alignment: .leading, spacing: Theme.Space.sm) {
                    ErrorLine(text: error)
                    Button("Try again") {
                        Task { @MainActor in await app.retryChats() }
                    }
                    .font(.subheadline.weight(.medium))
                    .buttonStyle(.bordered)
                }
                .padding(.horizontal, Theme.Space.sm)
                .padding(.vertical, Theme.Space.md)
                .listRowBackground(Color.clear)
                .listRowSeparator(.hidden)
            } else {
                ForEach(0..<6, id: \.self) { index in
                    SkeletonBar(width: CGFloat(140 + (index * 37) % 90), height: 12)
                        .padding(.horizontal, Theme.Space.sm)
                        .frame(height: 40)
                        .listRowBackground(Color.clear)
                        .listRowSeparator(.hidden)
                }
            }
        } else if sections.isEmpty {
            emptyState
                .listRowBackground(Color.clear)
                .listRowSeparator(.hidden)
        } else {
            ForEach(sections) { section in
                SectionLabel(title: section.title)
                ForEach(section.chats) { chat in
                    chatRow(chat)
                }
            }
        }
    }

    @ViewBuilder
    private var emptyState: some View {
        if query.trimmingCharacters(in: .whitespaces).isEmpty {
            ContentUnavailableView(
                "No chats yet",
                systemImage: "bubble.left.and.bubble.right",
                description: Text("Your conversations will appear here, on every device.")
            )
            .padding(.top, Theme.Space.xxl)
        } else {
            ContentUnavailableView.search(text: query)
                .padding(.top, Theme.Space.xxl)
        }
    }

    private func chatRow(_ chat: ChatSummary) -> some View {
        let isCurrent = app.chat.chatId == chat.id
        let ref = ChatRef(id: chat.id, title: chat.displayTitle)
        return Button {
            app.openChat(chat.id)
            didNavigate()
        } label: {
            ChatRow(chat: chat, isCurrent: isCurrent, projectName: app.projectName(chat.projectId))
        }
        .buttonStyle(.plain)
        .listRowInsets(EdgeInsets(top: 1, leading: Theme.Space.xs, bottom: 1, trailing: Theme.Space.xs))
        .listRowSeparator(.hidden)
        .listRowBackground(rowBackground(selected: isCurrent))
        .swipeActions(edge: .leading, allowsFullSwipe: true) {
            Button {
                Task { @MainActor in await app.setStarred(chat.id, !chat.starred) }
            } label: {
                Label(Format.starTitle(chat.starred), systemImage: Format.starIcon(chat.starred))
            }
            // Warning yellow means "loading / partly on CPU"; Star stays neutral.
            .tint(Theme.textTertiary)
        }
        .swipeActions(edge: .trailing, allowsFullSwipe: false) {
            Button {
                app.deleting = ref
            } label: {
                Label("Delete", systemImage: "trash")
            }
            .tint(Theme.danger)
            Button {
                app.beginRename(ref)
            } label: {
                Label("Rename", systemImage: "pencil")
            }
            .tint(Theme.textTertiary)
        }
        .contextMenu {
            Button {
                Task { @MainActor in await app.setStarred(chat.id, !chat.starred) }
            } label: {
                Label(Format.starTitle(chat.starred), systemImage: Format.starIcon(chat.starred))
            }
            Button {
                app.beginRename(ref)
            } label: {
                Label("Rename", systemImage: "pencil")
            }
            if app.hasProjects {
                Button {
                    app.beginMove(ref)
                } label: {
                    Label("Move to project…", systemImage: "folder")
                }
            }
            Button(role: .destructive) {
                app.deleting = ref
            } label: {
                Label("Delete", systemImage: "trash")
            }
        }
    }

    private func rowBackground(selected: Bool) -> some View {
        RoundedRectangle(cornerRadius: Theme.Radius.row, style: .continuous)
            .fill(selected ? Theme.active : Color.clear)
            .padding(.horizontal, Theme.Space.xs)
    }

    private func startNewChat() {
        app.newChat()
        didNavigate()
    }

    private func didNavigate() {
        if endsSearchOnNavigate {
            query = ""
            isSearching = false
        }
        onNavigate()
    }
}

/// One chat in the list (with its project's name as a quiet suffix).
private struct ChatRow: View {
    let chat: ChatSummary
    let isCurrent: Bool
    var projectName: String? = nil

    var body: some View {
        HStack(spacing: Theme.Space.xs) {
            if chat.starred {
                Image(systemName: "star.fill")
                    .font(.caption2)
                    .foregroundStyle(Theme.textTertiary)
            }
            Text(chat.displayTitle)
                .font(.subheadline)
                .foregroundStyle(isCurrent ? Theme.text : Theme.textSecondary)
                .lineLimit(1)
                .truncationMode(.tail)
                .layoutPriority(1)
            if let projectName {
                Text(verbatim: projectName)
                    .font(.caption)
                    .foregroundStyle(Theme.textTertiary)
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
            Spacer(minLength: Theme.Space.xs)
            if chat.generating {
                PulsingDot(color: Theme.accent, size: 6)
                    .accessibilityLabel("Writing a reply")
            }
        }
        .padding(.horizontal, Theme.Space.sm)
        .frame(minHeight: 40)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(isCurrent ? [.isSelected, .isButton] : [.isButton])
    }
}

/// A quiet group heading ("Today", "Starred", ...).
private struct SectionLabel: View {
    let title: String

    var body: some View {
        Text(title)
            .font(.caption.weight(.medium))
            .foregroundStyle(Theme.textTertiary)
            .padding(.horizontal, Theme.Space.sm)
            .padding(.top, Theme.Space.md)
            .padding(.bottom, Theme.Space.xxs)
            .frame(maxWidth: .infinity, alignment: .leading)
            .listRowInsets(EdgeInsets(top: 0, leading: Theme.Space.xs, bottom: 0, trailing: Theme.Space.xs))
            .listRowSeparator(.hidden)
            .listRowBackground(Color.clear)
            .accessibilityAddTraits(.isHeader)
    }
}

/// Status of the PC and the account/settings row at the bottom of the sidebar.
private struct SidebarFooter: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        VStack(spacing: 0) {
            Hairline()
            Button {
                app.showModelPicker = true
            } label: {
                statusRow
            }
            .buttonStyle(RowButtonStyle())
            .accessibilityHint("Choose a model")

            Button {
                app.showSettings = true
            } label: {
                accountRow
            }
            .buttonStyle(RowButtonStyle())
            .accessibilityLabel("Settings")
        }
        .background(Theme.sidebar)
    }

    private var statusRow: some View {
        let summary = app.statusSummary
        return HStack(spacing: Theme.Space.sm) {
            StatusDot(color: summary.color, size: 6)
                .frame(width: 28)
            VStack(alignment: .leading, spacing: 2) {
                Text(summary.text)
                    .font(.footnote.weight(.medium))
                    .foregroundStyle(Theme.textSecondary)
                    .lineLimit(1)
                if !app.hardwareText.isEmpty {
                    Text(app.hardwareText)
                        .font(.caption)
                        .foregroundStyle(Theme.textTertiary)
                        .lineLimit(1)
                }
            }
            Spacer(minLength: 0)
            Image(systemName: "chevron.up.chevron.down")
                .font(.caption.weight(Theme.iconWeight))
                .foregroundStyle(Theme.textTertiary)
        }
        .padding(.horizontal, Theme.Space.md)
        .padding(.vertical, 10)
        .frame(minHeight: 48)
    }

    private var accountRow: some View {
        HStack(spacing: Theme.Space.sm) {
            Text(String(app.displayName.prefix(1)).uppercased())
                .font(.footnote.weight(.semibold))
                .foregroundStyle(Theme.text)
                .frame(width: 28, height: 28)
                .background(Circle().fill(Theme.surfaceRaised))
                .overlay(Circle().strokeBorder(Theme.border, lineWidth: 1))
            Text(app.displayName)
                .font(.subheadline.weight(.medium))
                .foregroundStyle(Theme.text)
                .lineLimit(1)
            Spacer(minLength: 0)
            Image(systemName: "gearshape")
                .font(.body.weight(Theme.iconWeight))
                .foregroundStyle(Theme.textSecondary)
        }
        .padding(.horizontal, Theme.Space.md)
        .padding(.vertical, 10)
        .frame(minHeight: 52)
    }
}
