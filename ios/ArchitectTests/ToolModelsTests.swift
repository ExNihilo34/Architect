import XCTest
@testable import Architect

/// Decoding of what Architect 2.0 sends (docs/API.md), against fixtures exported from the PC side,
/// including damaged ones: a bad step or source is left out, and never costs the message.
final class ToolModelsTests: XCTestCase {
    // MARK: A search reply

    func testSearchChatDecodes() throws {
        let chat = try Fixture.decode(Chat.self, "search_chat")
        XCTAssertEqual(chat.id, "c0ffee1234abcd56")
        XCTAssertTrue(chat.tools.web)
        XCTAssertEqual(chat.tools.webBy, "pc")
        XCTAssertEqual(chat.projectId, "")
        XCTAssertEqual(chat.effort, "")
        XCTAssertTrue(chat.queue.isEmpty)
        XCTAssertEqual(chat.messages.count, 2)

        let reply = chat.messages[1]
        XCTAssertEqual(reply.steps.map(\.id), ["s1", "s2"])
        XCTAssertEqual(reply.steps.map(\.kind), ["search", "page"])
        XCTAssertEqual(reply.steps.map(\.at), [103, 183])
        XCTAssertEqual(reply.steps[0].result, "5 results · DuckDuckGo")
        XCTAssertEqual(reply.steps[0].ms, 1240)
        XCTAssertEqual(reply.sources.map(\.n), [1, 2, 3, 4, 5])
        XCTAssertTrue(reply.sources[0].read)
        XCTAssertTrue(reply.sources[0].cited)
        XCTAssertEqual(reply.sources[0].url, "https://example.org/blog/router")
        XCTAssertEqual(reply.sources[0].site, "example.org")
        XCTAssertTrue(reply.notices.isEmpty)
        XCTAssertEqual(reply.stepsSummary, "Thought for 7 s · Searched the web · Read a page")
        XCTAssertEqual(reply.stats?.steps, 3)
        XCTAssertEqual(reply.stats?.thinkingMs, 7040)
        XCTAssertFalse(reply.content.isEmpty)
    }

    func testSearchStreamDecodesAndMerges() throws {
        let events = try Fixture.decode([StreamEvent].self, "search_events")
        XCTAssertFalse(events.isEmpty)
        XCTAssertEqual(events.filter { $0.type == "step" }.count, 4)
        XCTAssertTrue(events.filter { $0.type == "step" }.allSatisfy { $0.step != nil })

        var steps: [ToolStep] = []
        var sources: [Source] = []
        var reasoning = ""
        for event in events {
            if event.type == "delta" {
                reasoning += event.reasoning
            }
            if event.type == "step", let step = event.step {
                steps = StepMerge.merge(step, into: steps)
                sources = StepMerge.merge(sources: event.sources, into: sources)
            }
        }
        XCTAssertEqual(steps.map(\.id), ["s1", "s2"])
        XCTAssertEqual(steps.map(\.status), ["done", "done"])
        XCTAssertEqual(steps.map(\.at), [103, 183])
        XCTAssertEqual(sources.map(\.n), [1, 2, 3, 4, 5])
        XCTAssertTrue(sources[0].read)

        let done = try XCTUnwrap(events.last)
        XCTAssertEqual(done.type, "done")
        let final = try XCTUnwrap(done.message)
        XCTAssertEqual(final.steps.map(\.id), ["s1", "s2"])
        XCTAssertEqual(final.reasoning, reasoning)
        XCTAssertTrue(done.queue.isEmpty)
        XCTAssertNil(done.next)
    }

    // MARK: Damaged replies

    func testDamagedReplyKeepsWhatCanBeRead() throws {
        let reply = try Fixture.decode(ChatMessage.self, "search_reply_damaged")
        XCTAssertEqual(reply.id, "m8c1a2b3c4d5")
        XCTAssertFalse(reply.content.isEmpty)
        XCTAssertFalse(reply.reasoning.isEmpty)

        // "not a step" and the step without an id are left out; the rest stay, in order.
        XCTAssertEqual(reply.steps.map(\.id), ["s7", "s8", "s1", "s2"])
        let unknown = reply.steps[0]
        XCTAssertEqual(unknown.status, "exploded")
        XCTAssertEqual(unknown.shownStatus, "done", "an unknown status is drawn as finished")
        XCTAssertEqual(unknown.symbol, "wrench.and.screwdriver", "an unknown kind gets the generic glyph")
        XCTAssertNil(unknown.at, "an `at` that isn't a number is not known")
        XCTAssertFalse(unknown.isActive)
        let wrongTypes = reply.steps[1]
        XCTAssertEqual(wrongTypes.title, "")
        XCTAssertEqual(wrongTypes.detail, "")
        XCTAssertEqual(wrongTypes.result, "")
        XCTAssertEqual(wrongTypes.at, -5)

        // Only the web source with a whole number survives; its address is never opened.
        XCTAssertEqual(reply.sources.map(\.n), [3])
        XCTAssertNil(StepMerge.webURL(reply.sources[0]))

        XCTAssertTrue(reply.notices.isEmpty)
        XCTAssertEqual(reply.stepsSummary, "")
        XCTAssertEqual(reply.stats?.steps, 3)

        // The work row still has something to say: without the PC's summary, it is made from the
        // steps (s8 and s2 both read a page; the unknown s7 adds nothing).
        let label = StepMerge.workLabel(stepsSummary: reply.stepsSummary, live: false, steps: reply.steps,
                                        writing: true, thinkingMs: reply.stats?.thinkingMs ?? 0)
        XCTAssertEqual(label, StepMerge.WorkLabel(text: "Thought for 7 s · Searched the web · Read 2 pages", live: false))

        // The timeline copes with an `at` that is missing or below zero.
        let items = StepMerge.timeline(reasoning: reply.reasoning, steps: reply.steps)
        XCTAssertEqual(items.filter { if case .step = $0.kind { return true } else { return false } }.count, 4)
    }

    func testStepsAsStringBecomeEmpty() throws {
        let reply = try Fixture.decode(ChatMessage.self, "search_reply_steps_string")
        XCTAssertTrue(reply.steps.isEmpty)
        XCTAssertTrue(reply.sources.isEmpty)
        XCTAssertFalse(reply.content.isEmpty)
        XCTAssertEqual(reply.stepsSummary, "Thought for 7 s · Searched the web · Read a page")
    }

    func testOneBadMessageFieldNeverFailsTheChat() throws {
        let json = """
        {"id": "c1", "title": 5, "tools": "on", "queue": {"id": "x"}, "effort": ["low"], "projectId": null,
         "messages": [{"id": "m1", "role": "assistant", "content": "Hi", "steps": {"id": "s1"}, "sources": "1",
                       "notices": ["", "  ", "Web search was skipped: this model can't use tools."]}]}
        """
        let chat = try JSON.decode(Chat.self, from: Data(json.utf8))
        XCTAssertEqual(chat.id, "c1")
        XCTAssertEqual(chat.title, "")
        XCTAssertFalse(chat.tools.web)
        XCTAssertTrue(chat.queue.isEmpty)
        XCTAssertEqual(chat.effort, "")
        XCTAssertEqual(chat.projectId, "")
        XCTAssertEqual(chat.messages.count, 1)
        XCTAssertEqual(chat.messages[0].content, "Hi")
        XCTAssertTrue(chat.messages[0].steps.isEmpty)
        XCTAssertTrue(chat.messages[0].sources.isEmpty)
        XCTAssertEqual(chat.messages[0].notices, ["Web search was skipped: this model can't use tools."])
    }

    func testStepEventWithoutIdIsIgnored() throws {
        let json = #"{"type": "step", "messageId": "m1", "step": {"kind": "search", "status": "running"}}"#
        let event = try JSON.decode(StreamEvent.self, from: Data(json.utf8))
        XCTAssertEqual(event.type, "step")
        XCTAssertNil(event.step)
        XCTAssertEqual(StepMerge.merge(ToolStep(id: ""), into: []), [])
    }

    // MARK: Projects

    func testProjectDecodes() throws {
        let project = try Fixture.decode(Project.self, "project")
        XCTAssertEqual(project.id, "9f2c4e1ab07d4c11")
        XCTAssertEqual(project.displayName, "House renovation")
        XCTAssertTrue(project.starred)
        XCTAssertEqual(project.chats, 2)
        XCTAssertEqual(project.instructions, "Answer briefly. Prices in euros, with VAT.")
        XCTAssertEqual(project.files.map(\.name), ["Offer roof.pdf", "Insulation notes.md", "Site photos.pdf"])
        XCTAssertEqual(project.files.map(\.status), ["ready", "ready", "empty"])
        XCTAssertEqual(project.files[0].sizeBytes, 482_113)
        XCTAssertFalse(project.stillReading)

        let knowledge = try XCTUnwrap(project.knowledge)
        XCTAssertEqual(knowledge.mode, "full")
        XCTAssertEqual(knowledge.tokens, 958)
        XCTAssertEqual(knowledge.budget, 6553)
        XCTAssertEqual(knowledge.contextSize, 16384)
        XCTAssertTrue(knowledge.canSearch)

        let capacity = try XCTUnwrap(ProjectText.capacity(project.knowledge, files: project.files))
        XCTAssertEqual(capacity.text, "Read in full with every message · 6 % of Gemma 4 12B's context size")
        XCTAssertFalse(capacity.warn)
        XCTAssertTrue(capacity.bar)
        XCTAssertEqual(capacity.fill, 958.0 / 6553.0, accuracy: 0.0001)

        XCTAssertEqual(ProjectText.fileLine(project.files[0]).text, "PDF · 471 KB")
        XCTAssertFalse(ProjectText.fileLine(project.files[0]).warn)
        XCTAssertEqual(ProjectText.fileLine(project.files[1]).text, "Text · 384 B")
        XCTAssertEqual(ProjectText.fileLine(project.files[2]).text, project.files[2].note)
        XCTAssertTrue(ProjectText.fileLine(project.files[2]).warn)
    }

    func testProjectWithoutModel() throws {
        let project = try Fixture.decode(Project.self, "project_no_model")
        let knowledge = try XCTUnwrap(project.knowledge)
        XCTAssertEqual(knowledge.mode, "")
        let capacity = try XCTUnwrap(ProjectText.capacity(project.knowledge, files: project.files))
        XCTAssertEqual(capacity.text, ProjectText.noModel)
        XCTAssertFalse(capacity.bar)
    }

    func testProjectListDecodes() throws {
        let list = try Fixture.decode([Lossy<ProjectSummary>].self, "projects").compactMap(\.value)
        XCTAssertEqual(list.map(\.name), ["House renovation", "Book club", "Tax return 2026", "Garden plans"])
        XCTAssertEqual(list[0].files, 3)
        XCTAssertEqual(list[0].chats, 2)
        XCTAssertNotNil(list[0].updatedAt)
        XCTAssertEqual(ProjectText.filter(list, query: "BOOK").map(\.id), ["77aa88bb99cc0011"])
        XCTAssertEqual(ProjectText.filter(list, query: "receipts").map(\.name), ["Tax return 2026"])
        XCTAssertEqual(ProjectText.filter(list, query: "  ").count, 4)
    }

    func testProjectListSkipsBadEntries() throws {
        let json = #"[{"id": "p1", "name": "One"}, {"name": "No id"}, 7, null, {"id": "p2", "files": "many"}]"#
        let list = try JSON.decode([Lossy<ProjectSummary>].self, from: Data(json.utf8)).compactMap(\.value)
        XCTAssertEqual(list.map(\.id), ["p1", "p2"])
        XCTAssertEqual(list[1].displayName, "Project")
        XCTAssertEqual(list[1].files, 0)
    }

    func testProjectChatDecodes() throws {
        let chat = try Fixture.decode(Chat.self, "project_chat")
        XCTAssertEqual(chat.projectId, "9f2c4e1ab07d4c11")
        let reply = try XCTUnwrap(chat.messages.last)
        XCTAssertEqual(reply.sources.map(\.kind), ["file", "file"])
        // (File ids are made afresh by each export.)
        XCTAssertFalse(reply.sources[0].fileId.isEmpty)
        XCTAssertEqual(reply.sources[0].place, "page 2")
        XCTAssertEqual(StepMerge.sourceName(reply.sources[0]), "Offer roof.pdf, page 2")
        XCTAssertNil(StepMerge.webURL(reply.sources[0]), "a file source never opens an address")
        XCTAssertTrue(LinkRule.applies(projectId: chat.projectId, messages: chat.messages))
    }

    // MARK: Status and the feature gate

    func testStatusDuringAScreenRun() throws {
        let status = try Fixture.decode(ArchitectStatus.self, "status_screen")
        XCTAssertTrue(Features.has(Features.tools, in: status))
        XCTAssertTrue(Features.has(Features.projects, in: status))
        XCTAssertTrue(Features.has(Features.screen, in: status))
        XCTAssertTrue(Features.has(Features.effort, in: status))
        XCTAssertTrue(Features.has(Features.queue, in: status))
        XCTAssertTrue(Features.screenRunning(status))

        let screen = try XCTUnwrap(status.screen)
        XCTAssertTrue(screen.active)
        XCTAssertEqual(screen.action, 3)
        XCTAssertEqual(screen.maxActions, 15)
        XCTAssertEqual(screen.state, "running")

        XCTAssertEqual(status.model.tools, true)
        XCTAssertEqual(status.model.contextSize, 16384)
        XCTAssertEqual(status.model.thinking, true)
        XCTAssertEqual(status.model.effort ?? [], ["off", "low", "medium", "high"])
        let offer = Effort.offer(thinking: status.model.thinking, effort: status.model.effort)
        XCTAssertTrue(offer.canThink)
        XCTAssertEqual(offer.levels, ["auto", "off", "low", "medium", "high"])
    }

    func testStatusOfAnOlderPCHasNoFeatures() throws {
        let status = try Fixture.decode(ArchitectStatus.self, "status_1_0")
        XCTAssertTrue(status.features.isEmpty)
        XCTAssertNil(status.screen)
        XCTAssertNil(status.model.tools)
        XCTAssertNil(status.model.contextSize)
        XCTAssertNil(status.model.thinking)
        XCTAssertNil(status.model.effort)
        for feature in [Features.tools, Features.projects, Features.screen, Features.effort, Features.queue] {
            XCTAssertFalse(Features.has(feature, in: status), feature)
        }
        XCTAssertFalse(Features.screenRunning(status))
        XCTAssertFalse(Features.has(Features.tools, in: nil))
        XCTAssertFalse(Features.screenRunning(nil))
        // Not known yet: every level is offered, the PC decides.
        XCTAssertEqual(Effort.offer(thinking: nil, effort: nil).levels, Effort.levels)
    }

    func testScreenActiveWithoutTheFeatureIsIgnored() throws {
        let json = #"{"features": ["tools"], "screen": {"active": true}}"#
        let status = try JSON.decode(ArchitectStatus.self, from: Data(json.utf8))
        XCTAssertFalse(Features.screenRunning(status))
        let bad = try JSON.decode(ArchitectStatus.self, from: Data(#"{"features": "tools", "screen": 1}"#.utf8))
        XCTAssertTrue(bad.features.isEmpty)
        XCTAssertNil(bad.screen)
    }

    // MARK: Architect's own updates (2.1.1)

    func testAppUpdateIsDecodedAndSaidPlainly() throws {
        let json = #"{"appUpdate": {"state": "ready", "current": "2.1.1", "latest": "2.2.0", "mode": "auto", "canInstall": true}}"#
        let status = try JSON.decode(ArchitectStatus.self, from: Data(json.utf8))
        XCTAssertEqual(status.appUpdate?.latest, "2.2.0")
        XCTAssertTrue(status.appUpdate?.summary.contains("installs it by itself") ?? false)
        var ask = status.appUpdate ?? AppUpdateStatus()
        ask.mode = "ask"
        XCTAssertTrue(ask.summary.contains("Settings → About"))
        let older = try JSON.decode(ArchitectStatus.self, from: Data(#"{"features": []}"#.utf8))
        XCTAssertNil(older.appUpdate)
        let current = try JSON.decode(ArchitectStatus.self, from: Data(#"{"appUpdate": {"state": "current"}}"#.utf8))
        XCTAssertEqual(current.appUpdate?.summary, "")
    }

    // MARK: The queue and thinking

    func testChatWithQueueAndEffort() throws {
        let chat = try Fixture.decode(Chat.self, "chat_queue")
        XCTAssertTrue(chat.generating)
        XCTAssertEqual(chat.effort, "low")
        // The message without an id and the string are left out.
        XCTAssertEqual(chat.queue.map(\.id), ["q1a2b3c4", "q5e6f7a8"])
        XCTAssertEqual(chat.queue[0].via, "pc")
        XCTAssertNotNil(chat.queue[0].createdAt)
        XCTAssertEqual(chat.queue[1].images.count, 1)
        XCTAssertEqual(chat.queue[1].effort, "high")
        XCTAssertEqual(QueueText.preview(chat.queue[0]), "And what about Sunday?")
        XCTAssertEqual(QueueText.preview(chat.queue[1]), "Image")

        let failed = chat.messages[1]
        XCTAssertEqual(failed.effort, "high")
        XCTAssertEqual(failed.retryEffort, "low")
        XCTAssertTrue(Effort.isLevel(failed.retryEffort))
        XCTAssertEqual(Effort.retryLabel(failed.retryEffort), "Retry with Low thinking")
        XCTAssertTrue(chat.messages[3].pending)
    }

    func testQueueEvents() throws {
        let events = try Fixture.decode([StreamEvent].self, "queue_events")
        XCTAssertEqual(events.map(\.type), ["snapshot", "queue", "queue", "queue", "done", "error", "idle", "something-new"])
        XCTAssertEqual(events[0].queue.map(\.id), ["q1a2b3c4", "q5e6f7a8"])
        XCTAssertEqual(events[1].queue.map(\.id), ["q5e6f7a8"])
        XCTAssertTrue(events[2].queue.isEmpty, "a queue that isn't a list is empty")
        XCTAssertTrue(events[3].queue.isEmpty, "an absent queue is empty")
        XCTAssertEqual(events[4].next?.messageId, "u3")
        XCTAssertEqual(events[4].next?.assistantId, "a3")
        XCTAssertTrue(events[4].queue.isEmpty)
        XCTAssertEqual(events[5].queue.map(\.content), ["Still waiting"])
        XCTAssertFalse(events[5].error.isEmpty)
        XCTAssertNil(events[6].message)
    }

    func testQueueResponseWhenSentAtOnce() throws {
        let response = try Fixture.decode(QueueResponse.self, "queue_response")
        XCTAssertTrue(response.queue.isEmpty)
        let sent = try XCTUnwrap(response.sent)
        XCTAssertEqual(sent.assistantId, "a4")
        XCTAssertEqual(sent.message?.content, "Sent at once")
    }

    // MARK: Request bodies

    func testNewChatCarriesToolsEvenWhenTheSwitchWasNotTouched() throws {
        // The PC applies its "on in new chats" setting only when `tools` is there.
        let untouched = try JSON.encode(ChatToolsPatch(web: nil))
        XCTAssertEqual(String(decoding: untouched, as: UTF8.self), "{}")
        let on = try JSON.encode(ChatToolsPatch(web: true))
        XCTAssertEqual(String(decoding: on, as: UTF8.self), #"{"web":true}"#)

        var request = NewChatRequest(title: "", systemPrompt: "")
        let plain = try JSONSerialization.jsonObject(with: JSON.encode(request)) as? [String: Any]
        XCTAssertNil(plain?["tools"], "a PC without tools gets no new keys")
        XCTAssertNil(plain?["projectId"])
        request.tools = ChatToolsPatch(web: nil)
        let withTools = try JSONSerialization.jsonObject(with: JSON.encode(request)) as? [String: Any]
        let tools = try XCTUnwrap(withTools?["tools"] as? [String: Any])
        XCTAssertTrue(tools.isEmpty)
    }

    func testUploadBodyIsTheFileAsJSON() throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let source = folder.appendingPathComponent("source.bin")
        let destination = folder.appendingPathComponent("body.json")
        let name = "Notes \"draft\" / é.pdf"
        for count in [1, 2, 3, 4, 5, 6, 7, 100, 1000] {
            let bytes = Data((0..<count).map { UInt8(truncatingIfNeeded: $0 &* 37 &+ 11) })
            try bytes.write(to: source)
            // Pieces of any size join up (4 and 7 leave bytes over for the next piece).
            for chunk in [3, 4, 6, 7, 300, UploadBody.chunkBytes] {
                try UploadBody.write(name: name, from: source, to: destination, chunkBytes: chunk)
                let written = try Data(contentsOf: destination)
                let parsed = try JSONSerialization.jsonObject(with: written)
                let object = try XCTUnwrap(parsed as? [String: Any])
                XCTAssertEqual(object.count, 2)
                XCTAssertEqual(object["name"] as? String, name)
                XCTAssertEqual(object["data"] as? String, bytes.base64EncodedString(), "\(count) bytes in pieces of \(chunk)")
            }
        }
    }

    // MARK: Architect 2.1: a project's own chat and its threads

    func testThreadsAndArchitectsOwnMessagesDecode() throws {
        let json = """
        {"id": "aa11bb22cc33dd44", "title": "Compare the offers", "projectId": "9f2c4e1ab07d4c11", "kind": "thread",
         "thread": {"state": "waiting", "task": "Compare the three roof offers.", "question": "Which one?", "checklist": [{"text": "Read", "state": "done"}]},
         "messages": [
           {"id": "m1", "role": "user", "content": "Compare the three roof offers.", "via": "architect:task"},
           {"id": "m2", "role": "assistant", "content": "On it."},
           {"id": "m3", "role": "user", "content": "Go on with the next step.", "via": "architect:go-on"},
           {"id": "m4", "role": "user", "content": "The cheaper one.", "via": "pc"}]}
        """
        let chat = try JSONDecoder().decode(Chat.self, from: Data(json.utf8))
        XCTAssertEqual(chat.kind, "thread")
        XCTAssertEqual(chat.threadState, "waiting")
        XCTAssertEqual(chat.messages.map(\.isFromArchitect), [true, false, true, false])
        XCTAssertEqual(chat.messages[0].architectLabel, "Task")
        XCTAssertTrue(chat.messages[3].isUser)

        let summary = ChatSummary(chat: chat)
        XCTAssertFalse(summary.isPlain)
        XCTAssertEqual(summary.threadState, "waiting")
        XCTAssertEqual(ThreadRecord.label(summary.threadState), "Needs your answer")

        // What a 2.0 PC sends has none of this: an ordinary chat, as before.
        let old = try JSONDecoder().decode(ChatSummary.self, from: Data(#"{"id": "c1", "title": "Hi", "thread": 5, "kind": null}"#.utf8))
        XCTAssertTrue(old.isPlain)
        XCTAssertEqual(old.threadState, "")
        let listed = try JSONDecoder().decode(ChatSummary.self, from: Data(#"{"id": "c2", "kind": "project-chat", "projectId": "p"}"#.utf8))
        XCTAssertEqual(listed.kind, "project-chat")
        XCTAssertFalse(listed.isPlain)
    }
}
