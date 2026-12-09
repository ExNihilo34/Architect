import SwiftUI

/// The Files section of a project: the capacity line, Add file, the files on their way (one row
/// each, from the moment they are chosen), then the project's files. Swipe a file to remove it;
/// tap it to see the text the model reads. File names are drawn as plain text.
///
/// The file picker and the remove question belong to the screen (`ProjectView`): presentations
/// attached to a list section would be attached to each of its rows.
struct ProjectFilesSection: View {
    @Environment(AppModel.self) private var app
    let project: Project
    var onAdd: () -> Void
    var onRemove: (ProjectFile) -> Void

    var body: some View {
        let uploads = app.projects.uploads(for: project.id)
        Section {
            if let capacity = ProjectText.capacity(project.knowledge, files: project.files) {
                CapacityLine(capacity: capacity)
            }
            Button(action: onAdd) {
                Label("Add file", systemImage: "plus")
                    .font(.body)
                    .foregroundStyle(Theme.accent)
                    .frame(minHeight: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityHint("Choose files from the Files app")
            ForEach(uploads) { upload in
                UploadRow(upload: upload)
            }
            if project.files.isEmpty && uploads.isEmpty {
                Text(ProjectText.noFiles)
                    .font(.subheadline)
                    .foregroundStyle(Theme.textTertiary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            ForEach(project.files) { file in
                fileRow(file)
                    .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                        Button {
                            onRemove(file)
                        } label: {
                            Label("Remove", systemImage: "trash")
                        }
                        .tint(Theme.danger)
                    }
                    .contextMenu {
                        Button(role: .destructive) {
                            onRemove(file)
                        } label: {
                            Label("Remove", systemImage: "trash")
                        }
                    }
            }
        } header: {
            Text(verbatim: project.files.isEmpty ? "Files" : "Files · \(project.files.count)")
        }
        .listRowBackground(Theme.surface)
    }

    /// A file whose text can be shown opens the text viewer; one still being read, or without
    /// text, is only a row.
    @ViewBuilder
    private func fileRow(_ file: ProjectFile) -> some View {
        if ProjectFilesSection.hasText(file) {
            NavigationLink(value: ProjectRoute.file(FileRef(projectId: project.id, fileId: file.id, name: file.displayName))) {
                FileRow(file: file)
            }
            .accessibilityHint("Shows the text the model reads")
        } else {
            FileRow(file: file)
        }
    }

    static func hasText(_ file: ProjectFile) -> Bool {
        file.status != "processing" && file.status != "empty" && file.status != "failed"
    }
}

/// How much of the project the selected model can read, with a bar.
private struct CapacityLine: View {
    let capacity: ProjectText.Capacity

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(capacity.text)
                .font(.footnote)
                .foregroundStyle(Theme.textSecondary)
                .fixedSize(horizontal: false, vertical: true)
            if capacity.bar {
                ProgressLine(value: capacity.fill, color: capacity.warn ? Theme.warning : Theme.accent)
                    .accessibilityHidden(true)
            }
        }
        .padding(.vertical, 4)
        .accessibilityElement(children: .combine)
    }
}

/// A file of the project: its name, then its kind and size (or why it has no text).
private struct FileRow: View {
    let file: ProjectFile

    var body: some View {
        let line = ProjectText.fileLine(file)
        HStack(spacing: Theme.Space.sm) {
            Image(systemName: line.warn ? "exclamationmark.triangle" : "doc.text")
                .font(.body.weight(Theme.iconWeight))
                .foregroundStyle(line.warn ? Theme.warning : Theme.textTertiary)
                .frame(width: 22)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(verbatim: file.displayName)
                    .font(.subheadline)
                    .foregroundStyle(Theme.text)
                    .lineLimit(1)
                    .truncationMode(.middle)
                if file.status == "processing" {
                    ShimmerText(text: line.text, active: true)
                        .font(.footnote)
                        .foregroundStyle(Theme.textSecondary)
                } else {
                    Text(verbatim: line.text)
                        .font(line.warn ? .footnote : Theme.Typeface.meta)
                        .foregroundStyle(line.warn ? Theme.warning : Theme.textTertiary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 0)
        }
        .frame(minHeight: 44)
        .accessibilityElement(children: .combine)
    }
}

/// A file on its way to the PC: Waiting… → Uploading… 40 % (with x) → the finished row; or the
/// reason it was refused (with Dismiss), or "Upload interrupted." (with Try again).
private struct UploadRow: View {
    @Environment(AppModel.self) private var app
    let upload: ProjectsModel.Upload

    var body: some View {
        HStack(spacing: Theme.Space.sm) {
            Image(systemName: upload.phase == .refused ? "exclamationmark.triangle" : "arrow.up.doc")
                .font(.body.weight(Theme.iconWeight))
                .foregroundStyle(upload.phase == .refused ? Theme.warning : Theme.textTertiary)
                .frame(width: 22)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 3) {
                Text(verbatim: upload.name)
                    .font(.subheadline)
                    .foregroundStyle(Theme.text)
                    .lineLimit(1)
                    .truncationMode(.middle)
                if upload.phase == .uploading {
                    ProgressLine(value: upload.progress, color: Theme.accent)
                        .accessibilityHidden(true)
                }
                Text(verbatim: upload.statusText)
                    .font(.footnote)
                    .monospacedDigit()
                    .foregroundStyle(upload.phase == .refused ? Theme.warning : Theme.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: Theme.Space.xs)
            action
        }
        .frame(minHeight: 44)
        .accessibilityElement(children: .contain)
    }

    @ViewBuilder
    private var action: some View {
        switch upload.phase {
        case .waiting, .uploading:
            Button {
                app.projects.cancelUpload(upload.id)
            } label: {
                Image(systemName: "xmark")
            }
            .buttonStyle(IconButtonStyle())
            .accessibilityLabel(Text(verbatim: "Cancel adding \(upload.name)"))
        case .interrupted:
            Button("Try again") {
                app.projects.retryUpload(upload.id)
            }
            .font(.footnote.weight(.medium))
            .buttonStyle(.bordered)
        case .refused:
            Button("Dismiss") {
                app.projects.cancelUpload(upload.id)
            }
            .font(.footnote.weight(.medium))
            .foregroundStyle(Theme.textSecondary)
            .buttonStyle(.plain)
            .frame(minHeight: 44)
        }
    }
}
