import SwiftUI

/// "View text": the text the model reads from a project file, as plain monospaced text, a piece
/// at a time (20,000 characters each). Nothing in it is interpreted.
struct FileTextView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let file: FileRef
    /// Shown on its own (a source was tapped in a chat): a Done button closes it.
    var showsDone = false
    @State private var pages: [String] = []
    @State private var nextOffset = 0
    @State private var total = 0
    @State private var loading = false
    @State private var failure: String? = nil

    private var hasMore: Bool {
        !pages.isEmpty && nextOffset < total && !(pages.last ?? "").isEmpty
    }

    var body: some View {
        content
            .background(Theme.bg)
            .navigationTitle(file.name)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                if showsDone {
                    ToolbarItem(placement: .confirmationAction) {
                        Button("Done") { dismiss() }
                            .fontWeight(.semibold)
                    }
                }
            }
            .toolbarBackground(Theme.bg, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
            .task {
                if pages.isEmpty {
                    await loadMore()
                }
            }
    }

    @ViewBuilder
    private var content: some View {
        if pages.isEmpty {
            if let failure {
                VStack(spacing: Theme.Space.md) {
                    Text(failure)
                        .font(.body)
                        .foregroundStyle(Theme.textSecondary)
                        .multilineTextAlignment(.center)
                        .fixedSize(horizontal: false, vertical: true)
                    if failure != ProjectText.fileGone {
                        Button("Try again") {
                            Task { @MainActor in await loadMore() }
                        }
                        .buttonStyle(.bordered)
                    }
                }
                .padding(Theme.Space.xl)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                VStack(alignment: .leading, spacing: 10) {
                    SkeletonBar(width: 220, height: 12)
                    SkeletonBar(height: 12)
                    SkeletonBar(height: 12)
                    SkeletonBar(width: 260, height: 12)
                    Spacer(minLength: 0)
                }
                .padding(Theme.Space.md)
                .accessibilityElement()
                .accessibilityLabel("Loading the text")
            }
        } else {
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 0) {
                    Text(ProjectText.viewTextLine)
                        .font(.footnote)
                        .foregroundStyle(Theme.textTertiary)
                        .padding(.bottom, Theme.Space.sm)
                    if total == 0 && (pages.first ?? "").isEmpty {
                        Text(ProjectText.emptyFile)
                            .font(.body)
                            .foregroundStyle(Theme.textSecondary)
                    }
                    ForEach(pages.indices, id: \.self) { index in
                        Text(verbatim: pages[index])
                            .font(Theme.Typeface.code)
                            .foregroundStyle(Theme.text)
                            .lineSpacing(3)
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    if hasMore {
                        Button {
                            Task { @MainActor in await loadMore() }
                        } label: {
                            Text(loading ? "Loading…" : "Show more")
                                .font(.subheadline.weight(.medium))
                                .frame(maxWidth: .infinity, minHeight: 44)
                        }
                        .buttonStyle(.bordered)
                        .disabled(loading)
                        .padding(.top, Theme.Space.md)
                    }
                }
                .padding(Theme.Space.md)
            }
        }
    }

    /// Fetches the next piece. Offsets count Unicode scalars, as the PC (Python) counts characters.
    private func loadMore() async {
        guard !loading else { return }
        loading = true
        do {
            let page = try await app.projects.text(projectId: file.projectId, fileId: file.fileId, offset: nextOffset)
            pages.append(page.text)
            total = page.total
            nextOffset = page.offset + page.text.unicodeScalars.count
            failure = nil
        } catch {
            if (error as? APIError)?.statusCode == 404 {
                failure = ProjectText.fileGone
            } else {
                failure = app.report(error, toast: !pages.isEmpty) ?? "The text couldn't be loaded."
            }
        }
        loading = false
    }
}
