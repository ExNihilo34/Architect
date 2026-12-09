import SwiftUI

/// The main column: greeting on a new chat, otherwise the conversation; composer at the bottom.
struct ChatScreen: View {
    @Environment(AppModel.self) private var app
    var onOpenSidebar: (() -> Void)?
    @FocusState private var composerFocused: Bool
    /// A voice conversation in the chat on screen (it ends when another chat opens).
    @State private var talk = TalkController()

    var body: some View {
        let controller = app.chat
        content(controller)
            .id(controller.viewID)
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(Theme.bg)
            .safeAreaInset(edge: .bottom, spacing: 0) {
                ComposerBar(controller: controller, focus: $composerFocused, talk: talk)
            }
            .onChange(of: controller.viewID) { _, _ in
                talk.end()
            }
            .onDisappear {
                talk.end()
            }
            .safeAreaInset(edge: .top, spacing: 0) {
                VStack(spacing: 0) {
                    ConnectionBanner()
                    if app.screenActive {
                        ScreenBanner()
                            .transition(.move(edge: .top).combined(with: .opacity))
                    }
                }
                .animation(Theme.Motion.menu, value: app.screenActive)
            }
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                toolbarContent(controller)
            }
            .toolbarBackground(Theme.bg, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
    }

    @ViewBuilder
    private func content(_ controller: ChatController) -> some View {
        if controller.isEmpty {
            EmptyChatView(controller: controller, focus: $composerFocused)
        } else if controller.isLoading && controller.messages.isEmpty {
            ChatSkeleton()
        } else if let error = controller.loadError, controller.messages.isEmpty {
            ContentUnavailableView {
                Label("Couldn't open this chat", systemImage: "exclamationmark.bubble")
            } description: {
                Text(error)
            } actions: {
                Button("Try again") {
                    Task { @MainActor in await controller.load() }
                }
                .buttonStyle(.bordered)
            }
        } else {
            ConversationView(controller: controller)
        }
    }

    @ToolbarContentBuilder
    private func toolbarContent(_ controller: ChatController) -> some ToolbarContent {
        if let onOpenSidebar {
            ToolbarItem(placement: .topBarLeading) {
                Button(action: onOpenSidebar) {
                    Image(systemName: "line.3.horizontal")
                        .fontWeight(Theme.iconWeight)
                }
                .accessibilityLabel("Chats")
            }
        }
        ToolbarItem(placement: .principal) {
            ChatTitleView(controller: controller)
        }
        ToolbarItem(placement: .topBarTrailing) {
            Button {
                app.newChat()
                composerFocused = false
            } label: {
                Image(systemName: "square.and.pencil")
                    .fontWeight(Theme.iconWeight)
            }
            .disabled(controller.isEmpty)
            .accessibilityLabel("New chat")
        }
    }
}

/// Centre of the navigation bar. The composer already names the model, so this shows the
/// server/model status only when it needs attention (loading, a problem, no model): nothing on a
/// new chat otherwise, and just the chat title (with its menu) in a conversation.
private struct ChatTitleView: View {
    @Environment(AppModel.self) private var app
    let controller: ChatController

    /// The project of the chat on screen, when the PC knows it ("Project / Chat" in the title).
    private var projectName: String? {
        app.projectName(controller.projectId)
    }

    private var spokenTitle: String {
        guard let projectName else { return controller.displayTitle }
        return "\(projectName) / \(controller.displayTitle)"
    }

    var body: some View {
        Group {
            if controller.chatId == nil {
                if !app.statusSummary.isQuiet {
                    statusPill
                } else if let projectName {
                    // A new chat in a project: the project's name leads back to it.
                    Button {
                        app.openProjects(at: controller.projectId)
                    } label: {
                        projectLabel(projectName)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(Text(verbatim: "Project: \(projectName)"))
                    .accessibilityHint("Opens the project")
                } else {
                    Color.clear.frame(width: 1, height: 1)
                }
            } else {
                Menu {
                    chatMenu
                } label: {
                    titleLabel
                }
                .accessibilityLabel(spokenTitle)
                .accessibilityHint("Chat options")
            }
        }
        // The navigation bar has a fixed height: stop growing before it overflows.
        .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
    }

    private var statusPill: some View {
        let summary = app.statusSummary
        return Button {
            app.showModelPicker = true
        } label: {
            HStack(spacing: 6) {
                StatusDot(color: summary.color, size: 6)
                Text(summary.text)
                    .font(.subheadline.weight(.medium))
                    .monospacedDigit()
                    .foregroundStyle(Theme.textSecondary)
                    .lineLimit(1)
                Image(systemName: "chevron.down")
                    .font(.caption2.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.textTertiary)
            }
            .frame(maxWidth: 240, minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(summary.text)
        .accessibilityHint("Choose a model")
    }

    private func projectLabel(_ name: String) -> some View {
        HStack(spacing: 6) {
            Image(systemName: "folder")
                .font(.caption.weight(Theme.iconWeight))
                .foregroundStyle(Theme.textTertiary)
            Text(verbatim: name)
                .font(.subheadline.weight(.medium))
                .foregroundStyle(Theme.textSecondary)
                .lineLimit(1)
        }
        .frame(maxWidth: 240, minHeight: 44)
        .contentShape(Rectangle())
    }

    private var titleLabel: some View {
        let summary = app.statusSummary
        return VStack(spacing: 1) {
            HStack(spacing: 4) {
                if let projectName {
                    // "Project / Chat": the project's name is quiet and gives way first.
                    Text(verbatim: "\(projectName) /")
                        .font(.subheadline)
                        .foregroundStyle(Theme.textTertiary)
                        .lineLimit(1)
                        .layoutPriority(0)
                }
                Text(controller.displayTitle)
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(Theme.text)
                    .lineLimit(1)
                    .layoutPriority(1)
                Image(systemName: "chevron.down")
                    .font(.caption2.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.textTertiary)
            }
            if !summary.isQuiet {
                HStack(spacing: 4) {
                    StatusDot(color: summary.color, size: 5)
                    Text(summary.text)
                        .font(.caption2)
                        .monospacedDigit()
                        .foregroundStyle(Theme.textTertiary)
                        .lineLimit(1)
                }
            }
        }
        .frame(maxWidth: 240)
    }

    @ViewBuilder
    private var chatMenu: some View {
        let ref = ChatRef(id: controller.chatId ?? "", title: controller.displayTitle)
        Button {
            Task { @MainActor in await app.setStarred(ref.id, !controller.starred) }
        } label: {
            Label(Format.starTitle(controller.starred), systemImage: Format.starIcon(controller.starred))
        }
        Button {
            app.beginRename(ref)
        } label: {
            Label("Rename", systemImage: "pencil")
        }
        Button {
            app.showModelPicker = true
        } label: {
            Label("Choose model", systemImage: "cpu")
        }
        if app.hasProjects {
            Button {
                app.beginMove(ref)
            } label: {
                Label("Move to project…", systemImage: "folder")
            }
            if projectName != nil {
                Button {
                    app.openProjects(at: controller.projectId)
                } label: {
                    Label("Open project", systemImage: "folder.badge.gearshape")
                }
            }
        }
        Divider()
        Button(role: .destructive) {
            app.deleting = ref
        } label: {
            Label("Delete", systemImage: "trash")
        }
    }
}

/// A slim banner under the navigation bar while the connection to the PC is being restored.
private struct ConnectionBanner: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        VStack(spacing: 0) {
            banner
        }
        .animation(Theme.Motion.menu, value: app.connection == .reconnecting)
    }

    @ViewBuilder
    private var banner: some View {
        if app.connection == .reconnecting {
            HStack(spacing: Theme.Space.xs) {
                ProgressView()
                    .controlSize(.mini)
                    .tint(Theme.textSecondary)
                Text("Reconnecting to your PC…")
                    .font(.footnote)
                    .foregroundStyle(Theme.textSecondary)
            }
            .frame(maxWidth: .infinity)
            .padding(.vertical, 6)
            .background(Theme.surface)
            .overlay(alignment: .bottom) { Hairline() }
            .transition(.move(edge: .top).combined(with: .opacity))
            .accessibilityElement(children: .combine)
        }
    }
}

/// Placeholder shown while a chat loads.
private struct ChatSkeleton: View {
    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.xl) {
            HStack {
                Spacer(minLength: 80)
                SkeletonBar(width: 180, height: 38)
            }
            VStack(alignment: .leading, spacing: 10) {
                SkeletonBar(height: 12)
                SkeletonBar(height: 12)
                SkeletonBar(width: 220, height: 12)
            }
            HStack {
                Spacer(minLength: 80)
                SkeletonBar(width: 140, height: 38)
            }
            VStack(alignment: .leading, spacing: 10) {
                SkeletonBar(height: 12)
                SkeletonBar(width: 260, height: 12)
            }
            Spacer()
        }
        .padding(.horizontal, Theme.Space.md)
        .padding(.top, Theme.Space.lg)
        .frame(maxWidth: 768)
        .frame(maxWidth: .infinity)
        .accessibilityLabel("Loading chat")
    }
}
