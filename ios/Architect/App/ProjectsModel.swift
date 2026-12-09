import Foundation
import Observation
import UIKit

/// Projects on the phone (docs/API.md "Projects", design 1.3): the list, the one project that is
/// open, and the files being added. Only used when the PC lists "projects" in Status.features; a
/// 404 or 501 on the list means this PC has no projects after all, and they stay hidden.
@MainActor
@Observable
final class ProjectsModel {
    /// One file on its way to the PC. The PC takes one upload at a time, so they go one after the
    /// other; each is a row on its project's Files section until the PC has it.
    struct Upload: Identifiable, Equatable {
        enum Phase: Equatable {
            case waiting
            case uploading
            case refused
            case interrupted
        }

        let id = UUID()
        let projectId: String
        let name: String
        /// A copy of the chosen file in this app's temporary folder ("" when it couldn't be read).
        let fileURL: URL?
        let size: Int64
        var phase: Phase
        var progress: Double = 0
        var error = ""
        var tries = 0
        var holdUntil: Date? = nil
        /// Sent again once by itself after the connection broke (the PC closes it when it refuses
        /// an upload before reading it, and the phone may then see only a lost connection).
        var resent = false

        /// The words of the row.
        var statusText: String {
            switch phase {
            case .uploading:
                return "Uploading… \(Int((max(0, min(1, progress)) * 100).rounded())) %"
            case .interrupted:
                // (A temporary refusal, such as screen control running, says why.)
                return error.isEmpty ? ProjectText.interrupted : error
            case .refused:
                return error
            case .waiting:
                return ProjectText.waiting
            }
        }
    }

    // MARK: The list

    private(set) var list: [ProjectSummary] = []
    private(set) var listLoaded = false
    private(set) var listError: String? = nil
    /// The PC answered the list with 404 or 501: it has no projects.
    private(set) var unavailable = false

    // MARK: The open project

    private(set) var project: Project? = nil
    private(set) var openId: String? = nil
    private(set) var isLoading = false
    private(set) var loadError: String? = nil
    /// The open project was deleted (here or elsewhere).
    private(set) var isGone = false

    // MARK: Uploads

    private(set) var uploads: [Upload] = []

    @ObservationIgnored weak var app: AppModel?
    @ObservationIgnored private var pollTask: Task<Void, Never>? = nil
    @ObservationIgnored private var uploadTask: Task<Void, Never>? = nil
    @ObservationIgnored private var runningUpload: UUID? = nil
    /// Projects deleted here whose Undo time hasn't run out: project id -> the chats that go with it.
    @ObservationIgnored private var pendingDeletes: [String: Set<String>] = [:]
    @ObservationIgnored private var deleteTasks: [String: Task<Void, Never>] = [:]

    // MARK: Session

    /// Signed out: everything goes.
    func reset() {
        pollTask?.cancel()
        pollTask = nil
        uploadTask?.cancel()
        uploadTask = nil
        runningUpload = nil
        for task in deleteTasks.values {
            task.cancel()
        }
        deleteTasks = [:]
        pendingDeletes = [:]
        for upload in uploads {
            removeCopy(upload)
        }
        uploads = []
        list = []
        listLoaded = false
        listError = nil
        unavailable = false
        project = nil
        openId = nil
        isLoading = false
        loadError = nil
        isGone = false
    }

    // MARK: The list

    func refreshList() async {
        guard let api = app?.api, app?.features.contains("projects") == true else { return }
        do {
            let fetched = try await api.get([Lossy<ProjectSummary>].self, "/api/projects")
            let items = fetched.compactMap { $0.value }.filter { pendingDeletes[$0.id] == nil }
            if items != list {
                list = items
            }
            if let open = app?.chat, open.isEmpty, !open.projectId.isEmpty, !items.contains(where: { $0.id == open.projectId }) {
                leaveGoneProject(open.projectId)
            }
            listLoaded = true
            listError = nil
            unavailable = false
        } catch let error as APIError where error.statusCode == 404 || error.statusCode == 501 {
            unavailable = true
            listLoaded = true
        } catch {
            let message = app?.report(error, toast: false)
            if !listLoaded {
                listError = message
            }
        }
    }

    func retryList() async {
        listError = nil
        await refreshList()
    }

    /// Chats of a project from the chat list, newest first (the list is sorted already).
    func chats(of projectId: String) -> [ChatSummary] {
        (app?.chats ?? []).filter { $0.projectId == projectId }
    }

    /// The chat list leaves these out while a project delete with its chats can still be undone.
    func hidesChat(_ id: String) -> Bool {
        pendingDeletes.values.contains { $0.contains(id) }
    }

    /// Creates a project. Returns it, or nil after showing why not.
    func create(name: String, description: String = "") async -> Project? {
        guard let app, let api = app.api else { return nil }
        let clean = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return nil }
        do {
            let created = try await api.send(
                Project.self, "POST", "/api/projects",
                body: NewProjectRequest(name: clean, description: description.trimmingCharacters(in: .whitespacesAndNewlines))
            )
            Haptics.success()
            await refreshList()
            return created
        } catch {
            app.report(error)
            return nil
        }
    }

    /// Changes a project (name, star, instructions). Returns true when the PC kept it.
    @discardableResult
    func patch(_ id: String, _ change: ProjectPatch) async -> Bool {
        guard let app, let api = app.api else { return false }
        do {
            let updated = try await api.send(Project.self, "PATCH", "/api/projects/\(id)", body: change)
            if openId == id {
                project = updated
            }
            if let index = list.firstIndex(where: { $0.id == id }) {
                list[index].name = updated.name
                list[index].description = updated.description
                list[index].starred = updated.starred
            }
            await refreshList()
            return true
        } catch {
            if (error as? APIError)?.statusCode == 404 && openId == id {
                isGone = true
            }
            app.report(error)
            return false
        }
    }

    /// Deletes a project after the Undo time (10 seconds). `withChats`: its chats go too.
    func delete(_ summary: ProjectSummary, withChats: Bool) {
        guard let app, pendingDeletes[summary.id] == nil else { return }
        let id = summary.id
        let chatIds = Set(chats(of: id).map { $0.id })
        pendingDeletes[id] = withChats ? chatIds : []
        let index = list.firstIndex(where: { $0.id == id })
        list.removeAll { $0.id == id }
        if openId == id {
            app.projectsPath.removeAll()
        }
        if withChats, let open = app.chat.chatId, chatIds.contains(open) {
            app.newChat()
        }
        leaveGoneProject(id)
        Task { await app.refreshChats() }

        deleteTasks[id] = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(ProjectText.undoSeconds * 1_000_000_000))
            if Task.isCancelled { return }
            await self?.finishDelete(id, withChats: withChats)
        }
        let undo = ToastAction(label: "Undo") { [weak self] in
            self?.undoDelete(summary, at: index)
        }
        app.showToast(ProjectText.deleted, icon: "trash", action: undo, seconds: ProjectText.undoSeconds)
    }

    private func undoDelete(_ summary: ProjectSummary, at index: Int?) {
        guard pendingDeletes[summary.id] != nil else { return }
        deleteTasks[summary.id]?.cancel()
        deleteTasks[summary.id] = nil
        pendingDeletes[summary.id] = nil
        if !list.contains(where: { $0.id == summary.id }) {
            list.insert(summary, at: min(index ?? 0, list.count))
        }
        guard let app else { return }
        Task {
            await app.refreshChats()
        }
    }

    /// Tells the PC. While Architect controls the PC (423) it is tried again every 5 seconds, for at
    /// most 10 minutes, as the run must end by then.
    private func finishDelete(_ id: String, withChats: Bool) async {
        guard let app, let api = app.api else { return }
        var attempts = 0
        while true {
            do {
                try await api.call("DELETE", "/api/projects/\(id)?chats=\(withChats ? "delete" : "keep")")
                break
            } catch let error as APIError where error.statusCode == 423 && attempts < 120 {
                attempts += 1
                try? await Task.sleep(nanoseconds: 5_000_000_000)
                if Task.isCancelled { return }
            } catch let error as APIError where error.statusCode == 404 {
                break
            } catch {
                pendingDeletes[id] = nil
                deleteTasks[id] = nil
                app.report(APIError.server(status: 0, message: "The project couldn't be deleted. \(error.localizedDescription)"))
                await app.refreshChats()
                return
            }
        }
        pendingDeletes[id] = nil
        deleteTasks[id] = nil
        uploads.filter { $0.projectId == id }.forEach { cancelUpload($0.id) }
        await app.refreshChats()
    }

    /// The new, empty chat on screen was to be made in a project that is gone: it is made outside
    /// it instead (what is typed in it stays), so its first message isn't refused with 404.
    private func leaveGoneProject(_ id: String) {
        guard let app, app.chat.isEmpty, !id.isEmpty, app.chat.projectId == id else { return }
        app.chat.didMove(to: "")
    }

    // MARK: The open project

    /// The project screen appeared: load the project, and keep it fresh while files are read.
    func open(_ id: String) {
        if openId != id {
            project = nil
            isGone = false
            loadError = nil
        }
        openId = id
        Task { await load() }
    }

    /// The project screen went away: stop asking.
    func close(_ id: String) {
        guard openId == id else { return }
        pollTask?.cancel()
        pollTask = nil
    }

    func load() async {
        guard let id = openId, let app, let api = app.api else { return }
        if project?.id != id {
            isLoading = true
        }
        do {
            let fetched = try await api.get(Project.self, "/api/projects/\(id)")
            guard openId == id else { return }
            project = fetched
            isLoading = false
            loadError = nil
            isGone = false
            if let index = list.firstIndex(where: { $0.id == id }) {
                var summary = ProjectSummary(project: fetched)
                summary.updatedAt = list[index].updatedAt ?? fetched.updatedAt
                if list[index] != summary {
                    list[index] = summary
                }
            }
            if fetched.stillReading {
                poll(id)
            }
        } catch {
            guard openId == id else { return }
            isLoading = false
            if (error as? APIError)?.statusCode == 404 {
                isGone = true
                list.removeAll { $0.id == id }
                leaveGoneProject(id)
            } else {
                loadError = app.report(error, toast: project != nil)
            }
        }
    }

    /// While a file is being read, the project is fetched again every second.
    private func poll(_ id: String) {
        if pollTask != nil { return }
        pollTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_000_000_000)
            guard let self, !Task.isCancelled else { return }
            self.pollTask = nil
            if self.openId == id {
                await self.load()
            }
        }
    }

    func setInstructions(_ text: String) async -> Bool {
        guard let id = openId else { return false }
        return await patch(id, ProjectPatch(instructions: text))
    }

    /// Removes a file from the open project.
    func deleteFile(_ file: ProjectFile) async {
        guard let id = openId, let app, let api = app.api else { return }
        do {
            try await api.call("DELETE", "/api/projects/\(id)/files/\(file.id)")
        } catch let error as APIError where error.statusCode == 404 {
            // It was gone already.
        } catch {
            app.report(error)
            return
        }
        if var current = project, current.id == id {
            current.files.removeAll { $0.id == file.id }
            project = current
        }
        app.showToast("File removed", icon: "trash")
        await load()
        await refreshList()
    }

    // MARK: Uploads

    func uploads(for projectId: String) -> [Upload] {
        uploads.filter { $0.projectId == projectId }
    }

    /// Files chosen with Add file (from the Files app). Each becomes a row at once; what can't be
    /// sent says so in its row.
    func addFiles(_ urls: [URL], to projectId: String) {
        for url in urls {
            uploads.append(prepare(url, projectId: projectId))
        }
        pump()
    }

    /// Copies a chosen file into the app's temporary folder while access to it is granted, so it
    /// can be sent later (and again after an interruption).
    private func prepare(_ url: URL, projectId: String) -> Upload {
        let name = url.lastPathComponent.isEmpty ? "file" : url.lastPathComponent
        let scoped = url.startAccessingSecurityScopedResource()
        defer {
            if scoped {
                url.stopAccessingSecurityScopedResource()
            }
        }
        let size = Int64((try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? -1)
        if size == 0 {
            return Upload(projectId: projectId, name: name, fileURL: nil, size: 0, phase: .refused, error: ProjectText.emptyFile)
        }
        if size > ProjectText.maxFileBytes {
            return Upload(projectId: projectId, name: name, fileURL: nil, size: size, phase: .refused, error: ProjectText.tooLarge)
        }
        let folder = FileManager.default.temporaryDirectory
            .appendingPathComponent("uploads", isDirectory: true)
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let copy = folder.appendingPathComponent(name)
        do {
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            try FileManager.default.copyItem(at: url, to: copy)
        } catch {
            return Upload(projectId: projectId, name: name, fileURL: nil, size: max(0, size), phase: .refused, error: ProjectText.unreadable)
        }
        return Upload(projectId: projectId, name: name, fileURL: copy, size: max(0, size), phase: .waiting)
    }

    /// The x of a waiting or running upload, and Dismiss of a refused one: the row goes.
    func cancelUpload(_ id: UUID) {
        guard let index = uploads.firstIndex(where: { $0.id == id }) else { return }
        let upload = uploads.remove(at: index)
        removeCopy(upload)
        if runningUpload == id {
            uploadTask?.cancel()
            uploadTask = nil
            runningUpload = nil
        }
        pump()
    }

    /// "Try again" after an interruption.
    func retryUpload(_ id: UUID) {
        guard let index = uploads.firstIndex(where: { $0.id == id }), uploads[index].phase == .interrupted else { return }
        uploads[index].phase = .waiting
        uploads[index].progress = 0
        uploads[index].error = ""
        uploads[index].tries = 0
        uploads[index].resent = false
        pump()
    }

    /// Sends the next waiting file, if none is on its way.
    private func pump() {
        guard runningUpload == nil else { return }
        let now = Date()
        guard let next = uploads.first(where: { $0.phase == .waiting && ($0.holdUntil.map { $0 <= now } ?? true) }) else { return }
        runningUpload = next.id
        uploadTask = Task { [weak self] in
            await self?.send(next.id)
            guard let self else { return }
            if self.runningUpload == next.id {
                self.runningUpload = nil
                self.uploadTask = nil
            }
            self.pump()
        }
    }

    private func update(_ id: UUID, _ change: (inout Upload) -> Void) {
        guard let index = uploads.firstIndex(where: { $0.id == id }) else { return }
        change(&uploads[index])
    }

    private func send(_ id: UUID) async {
        guard let upload = uploads.first(where: { $0.id == id }), let app, let api = app.api else { return }
        guard let fileURL = upload.fileURL else {
            update(id) { $0.phase = .refused; $0.error = ProjectText.unreadable }
            return
        }
        update(id) { $0.phase = .uploading; $0.progress = 0 }
        let name = upload.name
        // The JSON body is written to a file piece by piece and sent from there, so neither the
        // file nor its base64 (about 27 MB for 20 MB) is ever held in memory whole.
        let bodyURL = FileManager.default.temporaryDirectory.appendingPathComponent("upload-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: bodyURL) }
        let written = await Task.detached(priority: .userInitiated) { () -> Bool in
            do {
                try UploadBody.write(name: name, from: fileURL, to: bodyURL)
                return true
            } catch {
                return false
            }
        }.value
        if Task.isCancelled { return }
        guard written else {
            update(id) { $0.phase = .refused; $0.error = ProjectText.unreadable }
            return
        }
        do {
            let file = try await api.upload(ProjectFile.self, "/api/projects/\(upload.projectId)/files", file: bodyURL) { [weak self] fraction in
                Task { @MainActor in
                    self?.update(id) { $0.progress = fraction }
                }
            }
            guard let index = uploads.firstIndex(where: { $0.id == id }) else { return }
            let done = uploads.remove(at: index)
            removeCopy(done)
            if openId == upload.projectId, var current = project, current.id == upload.projectId {
                current.files.removeAll { $0.id == file.id }
                current.files.insert(file, at: 0)
                project = current
            }
            if openId == upload.projectId {
                await load()
            }
            await refreshList()
        } catch is CancellationError {
            return
        } catch APIError.unauthorized {
            update(id) { $0.phase = .interrupted; $0.error = "" }
            app.handleUnauthorized()
        } catch let error as APIError {
            if Task.isCancelled { return }
            switch error {
            case .server(let status, let message) where status == 409 && message == ProjectText.uploadBusy:
                // Another device is uploading: wait a moment and try again by itself.
                let tries = upload.tries + 1
                if tries <= 30 {
                    update(id) { $0.tries = tries }
                    sendAgainSoon(id)
                } else {
                    update(id) { $0.phase = .refused; $0.error = message }
                }
            case .server(let status, _) where status == 408:
                update(id) { $0.phase = .interrupted; $0.error = "" }
            case .server(let status, let message) where status == 423:
                // Architect is controlling the PC: refused for now only, so it offers Try again.
                update(id) { $0.phase = .interrupted; $0.error = message }
            case .server(let status, let message):
                update(id) {
                    $0.phase = .refused
                    $0.error = message.isEmpty ? ProjectText.refusedFallback : message
                }
                if status == 404 {
                    // The project is gone: what still waits for it can't be sent either.
                    for other in uploads where other.projectId == upload.projectId && other.phase == .waiting {
                        update(other.id) { $0.phase = .refused; $0.error = ProjectText.gone }
                    }
                }
            case .unreachable where !upload.resent:
                // The connection broke. The PC also closes it when it refuses an upload before
                // reading it (busy, too large), and the phone may then see only that: send it
                // once more by itself, after a moment, to get the PC's answer.
                update(id) { $0.resent = true }
                sendAgainSoon(id)
            default:
                // The connection broke (the app went to the background, the network changed).
                update(id) { $0.phase = .interrupted; $0.error = "" }
            }
        } catch {
            update(id) { $0.phase = .interrupted; $0.error = "" }
        }
    }

    /// The upload waits a moment, then goes again by itself.
    private func sendAgainSoon(_ id: UUID) {
        update(id) {
            $0.phase = .waiting
            $0.progress = 0
            $0.holdUntil = Date().addingTimeInterval(1.5)
        }
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_600_000_000)
            self?.pump()
        }
    }

    private func removeCopy(_ upload: Upload) {
        guard let url = upload.fileURL else { return }
        try? FileManager.default.removeItem(at: url.deletingLastPathComponent())
    }

    // MARK: Text of a file

    /// One piece of a file's text (at most 20,000 characters from `offset`).
    func text(projectId: String, fileId: String, offset: Int) async throws -> FileTextPage {
        guard let api = app?.api else { throw APIError.unreachable }
        return try await api.get(FileTextPage.self, "/api/projects/\(projectId)/files/\(fileId)/text?offset=\(offset)&limit=20000")
    }
}
