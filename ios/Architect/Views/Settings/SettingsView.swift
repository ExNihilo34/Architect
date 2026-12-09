import SwiftUI

/// Settings: connection, models, the PC, About, and Sign out.
struct SettingsView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    @State private var confirmSignOut = false

    var body: some View {
        NavigationStack {
            List {
                connectionSection
                modelsSection
                pcSection
                aboutSection
                signOutSection
            }
            .listStyle(.insetGrouped)
            .scrollContentBackground(.hidden)
            .background(Theme.bg)
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                        .fontWeight(.semibold)
                }
            }
            .toolbarBackground(Theme.bg, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
            .refreshable {
                await app.loadModels()
            }
            .alert("Sign out of Architect?", isPresented: $confirmSignOut) {
                Button("Sign out", role: .destructive) {
                    Task { @MainActor in
                        await app.signOut()
                    }
                }
                Button("Cancel", role: .cancel) {}
            } message: {
                Text("This iPhone will be removed from Architect on your PC. To connect again you'll need a new pairing code.")
            }
        }
        .modifier(ToastHost())
        .presentationBackground(Theme.bg)
        .task {
            await app.loadModels()
        }
    }

    // MARK: Sections

    private var connectionSection: some View {
        Section {
            SettingsRow(title: "Server") {
                Text(app.serverAddress)
                    .font(Theme.Typeface.meta)
                    .foregroundStyle(Theme.textSecondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .textSelection(.enabled)
            }
            SettingsRow(title: "This device") {
                Text(app.deviceName.isEmpty ? "iPhone" : app.deviceName)
                    .foregroundStyle(Theme.textSecondary)
                    .lineLimit(1)
            }
            SettingsRow(title: "Status") {
                HStack(spacing: 6) {
                    StatusDot(color: connectionColor)
                    Text(connectionText)
                        .foregroundStyle(Theme.textSecondary)
                }
            }
        } header: {
            SettingsHeader(title: "Connection")
        }
        .listRowBackground(Theme.surface)
    }

    private var modelsSection: some View {
        Section {
            if let error = app.modelsError, app.models.isEmpty {
                VStack(alignment: .leading, spacing: Theme.Space.sm) {
                    ErrorLine(text: error)
                    Button("Try again") {
                        Task { @MainActor in await app.loadModels() }
                    }
                    .font(.subheadline.weight(.medium))
                    .buttonStyle(.bordered)
                }
                .padding(.vertical, Theme.Space.xxs)
            } else if app.models.isEmpty {
                Text(verbatim: app.modelsLoaded ? "No models on your PC yet. On your PC, open Architect → Settings → Models → Download." : "Loading models…")
                    .font(.subheadline)
                    .foregroundStyle(Theme.textTertiary)
            } else {
                ForEach(app.modelRows) { model in
                    HStack(spacing: Theme.Space.sm) {
                        ModelRowView(model: model, isCurrent: model.id == app.currentModelId)
                        if model.state == "loaded" {
                            Button("Unload") {
                                Task { @MainActor in
                                    await app.unloadModel()
                                }
                            }
                            .font(.subheadline.weight(.medium))
                            .buttonStyle(.bordered)
                            .tint(Theme.textSecondary)
                        }
                    }
                }
            }
        } header: {
            SettingsHeader(title: "Models")
        } footer: {
            Text("Unloading frees your PC's graphics memory, for example before playing a game. Architect loads the model again when you send a message.")
                .font(.footnote)
                .foregroundStyle(Theme.textTertiary)
        }
        .listRowBackground(Theme.surface)
    }

    private var pcSection: some View {
        Section {
            SettingsRow(title: "Hardware") {
                Text(app.hardwareText.isEmpty ? "Unknown" : app.hardwareText)
                    .font(.subheadline)
                    .foregroundStyle(Theme.textSecondary)
                    .multilineTextAlignment(.trailing)
            }
            if let engine = app.status?.engine, !engine.version.isEmpty {
                SettingsRow(title: "llama.cpp") {
                    Text(engine.backend.isEmpty ? engine.version : "\(engine.version) · \(engine.backend)")
                        .font(Theme.Typeface.meta)
                        .foregroundStyle(Theme.textSecondary)
                }
            }
        } header: {
            SettingsHeader(title: "Your PC")
        }
        .listRowBackground(Theme.surface)
    }

    private var aboutSection: some View {
        Section {
            HStack(spacing: Theme.Space.sm) {
                LogoMark(size: 28)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Architect for iPhone")
                        .font(.body.weight(.medium))
                        .foregroundStyle(Theme.text)
                    Text("Private AI that runs on your own PC.")
                        .font(.footnote)
                        .foregroundStyle(Theme.textTertiary)
                }
            }
            .padding(.vertical, 4)
            SettingsRow(title: "App version") {
                Text(appVersion)
                    .font(Theme.Typeface.meta)
                    .foregroundStyle(Theme.textSecondary)
            }
            if let version = app.status?.app.version, !version.isEmpty {
                SettingsRow(title: "Architect on your PC") {
                    Text(version)
                        .font(Theme.Typeface.meta)
                        .foregroundStyle(Theme.textSecondary)
                }
            }
            if let update = app.status?.appUpdate, !update.summary.isEmpty {
                Text(update.summary)
                    .font(.footnote)
                    .foregroundStyle(Theme.textSecondary)
                    .padding(.vertical, 2)
            }
        } header: {
            SettingsHeader(title: "About")
        }
        .listRowBackground(Theme.surface)
    }

    private var signOutSection: some View {
        Section {
            Button(role: .destructive) {
                confirmSignOut = true
            } label: {
                Text("Sign out")
                    .font(.body.weight(.medium))
                    .foregroundStyle(Theme.danger)
                    .frame(maxWidth: .infinity)
            }
        } footer: {
            Text("Signing out removes this iPhone from Architect. Your chats stay on your PC.")
                .font(.footnote)
                .foregroundStyle(Theme.textTertiary)
        }
        .listRowBackground(Theme.surface)
    }

    // MARK: Helpers

    private var appVersion: String {
        let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "1.0.1"
        let build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? ""
        return build.isEmpty ? version : "\(version) (\(build))"
    }

    private var connectionText: String {
        switch app.connection {
        case .online:
            return "Connected"
        case .reconnecting:
            return "Reconnecting…"
        case .connecting:
            return "Connecting…"
        }
    }

    private var connectionColor: Color {
        switch app.connection {
        case .online:
            return Theme.accent
        case .reconnecting:
            return Theme.warning
        case .connecting:
            return Theme.textTertiary
        }
    }
}

/// A settings row: label on the left, value on the right.
private struct SettingsRow<Value: View>: View {
    let title: String
    @ViewBuilder var value: Value

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.md) {
            Text(title)
                .font(.body)
                .foregroundStyle(Theme.text)
            Spacer(minLength: Theme.Space.xs)
            value
        }
        .accessibilityElement(children: .combine)
    }
}

private struct SettingsHeader: View {
    let title: String

    var body: some View {
        Text(title)
            .font(.footnote.weight(.medium))
            .foregroundStyle(Theme.textTertiary)
            .textCase(nil)
    }
}
