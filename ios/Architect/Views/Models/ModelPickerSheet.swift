import SwiftUI

/// Choose the model (a bottom sheet with the models on the PC).
struct ModelPickerSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            content
                .navigationTitle("Model")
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
        .modifier(ToastHost())
        .presentationDetents([.medium, .large])
        .presentationDragIndicator(.visible)
        // Grouped rows (`surface`) sit lighter than the background, as in Settings.
        .presentationBackground(Theme.bg)
        .presentationCornerRadius(Theme.Radius.dialog)
        .task {
            await app.loadModels()
        }
    }

    @ViewBuilder
    private var content: some View {
        if let error = app.modelsError, app.models.isEmpty {
            ContentUnavailableView {
                Label("Couldn't load models", systemImage: "exclamationmark.triangle")
            } description: {
                Text(error)
            } actions: {
                Button("Try again") {
                    Task { @MainActor in await app.loadModels() }
                }
                .buttonStyle(.bordered)
            }
        } else if !app.modelsLoaded && app.models.isEmpty {
            VStack(spacing: Theme.Space.md) {
                ForEach(0..<3, id: \.self) { _ in
                    VStack(alignment: .leading, spacing: 6) {
                        SkeletonBar(width: 180, height: 14)
                        SkeletonBar(width: 120, height: 10)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                Spacer()
            }
            .padding(Theme.Space.xl)
        } else if app.models.isEmpty {
            ContentUnavailableView {
                Label("No models yet", systemImage: "cpu")
            } description: {
                Text("No models on your PC yet. On your PC, open Architect → Settings → Models → Download.")
            }
        } else {
            List {
                Section {
                    ForEach(app.modelRows) { model in
                        Button {
                            // Close at once; the composer and a toast show the switch.
                            let target = app
                            dismiss()
                            Task { @MainActor in await target.selectModel(model) }
                        } label: {
                            ModelRowView(model: model, isCurrent: model.id == app.currentModelId, showsTools: app.hasTools)
                        }
                        .disabled(!model.usable)
                    }
                } footer: {
                    Text("Models run on your PC. Switching takes a moment while the new one loads.")
                        .font(.footnote)
                        .foregroundStyle(Theme.textTertiary)
                }
                .listRowBackground(Theme.surface)

                Section {
                    Button {
                        let target = app
                        dismiss()
                        Task { @MainActor in await target.unloadModel() }
                    } label: {
                        Label("Unload model (free GPU memory)", systemImage: "eject")
                            .font(.body)
                            .foregroundStyle(Theme.text)
                    }
                    .disabled(app.status?.model.state != "loaded" && app.status?.model.state != "loading")
                }
                .listRowBackground(Theme.surface)
            }
            .listStyle(.insetGrouped)
            .scrollContentBackground(.hidden)
        }
    }
}

/// A model: name, "Q4_K_M · 7.3 GB · Fits your GPU", progress while loading, check on the current one.
struct ModelRowView: View {
    let model: AIModel
    let isCurrent: Bool
    /// A PC with tools: "Tools" / "No tools" for a model Architect has seen loaded.
    var showsTools = false

    var body: some View {
        HStack(alignment: .center, spacing: Theme.Space.sm) {
            VStack(alignment: .leading, spacing: 3) {
                Text(model.displayName)
                    .font(.body.weight(.medium))
                    .foregroundStyle(model.usable ? Theme.text : Theme.textTertiary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                detailLine
                if model.state == "loading" {
                    ProgressLine(value: model.progress, color: Theme.warning)
                        .padding(.top, 4)
                }
                if !model.usable && !model.problem.isEmpty {
                    Text(model.problem)
                        .font(.caption)
                        .foregroundStyle(Theme.danger)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: Theme.Space.xs)
            if isCurrent {
                Image(systemName: "checkmark")
                    .font(.body.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.accent)
                    .accessibilityLabel("Current model")
            }
        }
        .padding(.vertical, 4)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
    }

    /// "Q4_K_M · 7.3 GB" in mono, then the fit (coloured), "Sees images" and "Tools" / "No tools",
    /// joined by " · ".
    /// Built with Text interpolation (`Text + Text` is deprecated in the iOS 26 SDK).
    private var detailLine: Text {
        var parts: [Text] = []
        let detail = Format.modelDetail(model)
        if !detail.isEmpty {
            parts.append(Text(verbatim: detail).font(Theme.Typeface.meta).foregroundColor(Theme.textTertiary))
        }
        if !model.fitText.isEmpty {
            parts.append(Text(verbatim: model.fitText).font(.caption).foregroundColor(Format.fitColor(model.fit)))
        }
        if model.vision {
            parts.append(Text("Sees images").font(.caption).foregroundColor(Theme.textTertiary))
        }
        if showsTools, let tools = model.tools {
            parts.append(Text(verbatim: tools ? "Tools" : "No tools").font(.caption).foregroundColor(Theme.textTertiary))
        }
        let separator = Text(verbatim: " · ").font(.caption).foregroundColor(Theme.textTertiary)
        guard var line = parts.first else { return Text(verbatim: "") }
        for part in parts.dropFirst() {
            line = Text("\(line)\(separator)\(part)")
        }
        return line
    }
}
