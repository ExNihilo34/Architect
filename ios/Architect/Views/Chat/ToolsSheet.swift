import SwiftUI

/// What opens after the tools sheet has closed (one sheet at a time).
enum ToolsFollowUp: Equatable {
    case pictures
    case models
}

/// The "+" sheet of the message box on a PC that lists "tools" (design 1.1, "The tools menu"):
/// `Add pictures`, then the `Web search` switch of this chat with the reason when it can't be used,
/// and the note the first time it is switched on. Screen control has no row here: it can only be
/// switched on at the PC itself. There is no "Tool settings" row either (the app changes no
/// settings).
struct ToolsSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let controller: ChatController
    @Binding var followUp: ToolsFollowUp?
    @AppStorage("architect.webNoteSeen") private var noteSeen = false
    @State private var showNote = false

    static let noPictures = "This model can't see pictures."
    static let noTools = "This model can't use tools."
    static let masterOff = "Web search is turned off on your PC: Settings → Tools."
    static let webNote = "The words the model searches for go to a search service (DuckDuckGo unless you set your own), and the sites it reads see your internet address, as when you browse. Your chats stay on this PC. The PC does the searching."

    var body: some View {
        NavigationStack {
            List {
                Section {
                    picturesRow
                }
                .listRowBackground(Theme.surface)

                Section {
                    webRow
                    if showNote && controller.webSwitch {
                        Text(ToolsSheet.webNote)
                            .font(.footnote)
                            .foregroundStyle(Theme.textSecondary)
                            .fixedSize(horizontal: false, vertical: true)
                            .padding(.vertical, 4)
                            .accessibilityAddTraits(.isStaticText)
                    }
                } header: {
                    Text("Tools")
                        .font(.caption.weight(.medium))
                        .foregroundStyle(Theme.textTertiary)
                }
                .listRowBackground(Theme.surface)
            }
            .listStyle(.insetGrouped)
            .scrollContentBackground(.hidden)
            .navigationTitle("Add pictures and tools")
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
        .task {
            // The master switch may have changed on the PC since the app last asked.
            await app.loadSettings()
        }
        .presentationDetents([.medium, .large])
        .presentationDragIndicator(.visible)
        .presentationBackground(Theme.bg)
        .presentationCornerRadius(Theme.Radius.dialog)
    }

    // MARK: Add pictures

    @ViewBuilder
    private var picturesRow: some View {
        let canSee = app.visionAvailable
        Button {
            followUp = .pictures
            dismiss()
        } label: {
            HStack(spacing: Theme.Space.sm) {
                Image(systemName: "photo")
                    .font(.body.weight(Theme.iconWeight))
                    .foregroundStyle(canSee ? Theme.textSecondary : Theme.textTertiary)
                    .frame(width: 24)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Add pictures")
                        .font(.body)
                        .foregroundStyle(canSee ? Theme.text : Theme.textTertiary)
                    if !canSee {
                        Text(ToolsSheet.noPictures)
                            .font(.footnote)
                            .foregroundStyle(Theme.textTertiary)
                    }
                }
                Spacer(minLength: 0)
            }
            .frame(minHeight: 52)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!canSee || controller.attachments.count >= 8)
    }

    // MARK: Web search

    /// Why the switch can't be used now, and whether "Choose a model" is the way out.
    private var webBlocked: (text: String, chooseModel: Bool)? {
        if app.webSearchMaster == false {
            return (ToolsSheet.masterOff, false)
        }
        if app.status?.model.tools == false {
            return (ToolsSheet.noTools, true)
        }
        return nil
    }

    private var webBinding: Binding<Bool> {
        Binding(
            get: { controller.webSwitch && app.webSearchMaster != false },
            set: { on in
                if on && !noteSeen {
                    noteSeen = true
                    showNote = true
                }
                Haptics.selection()
                Task { @MainActor in await controller.setWeb(on) }
            }
        )
    }

    @ViewBuilder
    private var webRow: some View {
        let blocked = webBlocked
        VStack(alignment: .leading, spacing: 6) {
            Toggle(isOn: webBinding) {
                HStack(spacing: Theme.Space.sm) {
                    Image(systemName: "globe")
                        .font(.body.weight(Theme.iconWeight))
                        .foregroundStyle(blocked == nil ? Theme.textSecondary : Theme.textTertiary)
                        .frame(width: 24)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Web search")
                            .font(.body)
                            .foregroundStyle(blocked == nil ? Theme.text : Theme.textTertiary)
                        Text("Look things up on the internet")
                            .font(.footnote)
                            .foregroundStyle(blocked == nil ? Theme.textSecondary : Theme.textTertiary)
                    }
                }
            }
            .tint(Theme.accent)
            .disabled(blocked != nil)
            .frame(minHeight: 52)
            .accessibilityHint(blocked?.text ?? "")

            if let blocked {
                HStack(alignment: .firstTextBaseline, spacing: Theme.Space.xs) {
                    Text(blocked.text)
                        .font(.footnote)
                        .foregroundStyle(Theme.textTertiary)
                        .fixedSize(horizontal: false, vertical: true)
                    if blocked.chooseModel {
                        Button {
                            followUp = .models
                            dismiss()
                        } label: {
                            Text(Effort.chooseModel)
                                .font(.footnote.weight(.medium))
                                .foregroundStyle(Theme.accent)
                                .frame(minHeight: 44)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(.leading, 24 + Theme.Space.sm)
            }
        }
    }
}

/// The icon-only pill of the message box while web search is on in this chat: an accent globe
/// in a soft accent circle. Tapping it turns web search off.
struct WebSearchPill: View {
    let controller: ChatController

    var body: some View {
        Button {
            Haptics.selection()
            Task { @MainActor in await controller.setWeb(false) }
        } label: {
            Image(systemName: "globe")
                .font(.callout.weight(Theme.iconWeight))
                .imageScale(.medium)
                .dynamicTypeSize(...DynamicTypeSize.accessibility1)
                .foregroundStyle(Theme.accent)
                .frame(width: 32, height: 32)
                .background(Circle().fill(Theme.accentSubtle))
                .frame(width: 44, height: 44)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Web search is on. Turn off")
    }
}
