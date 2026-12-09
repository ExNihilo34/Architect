import XCTest
@testable import Architect

/// Message actions (Architect 2.2): the same rules as the web app (tests/web/msgstate.test.mjs).
final class MessageRulesTests: XCTestCase {
    private func message(_ json: String) throws -> ChatMessage {
        try JSON.decode(ChatMessage.self, from: Data(json.utf8))
    }

    private func user(_ id: String, _ extra: String = "") throws -> ChatMessage {
        try message(#"{"id": "\#(id)", "role": "user", "content": "said \#(id)"\#(extra)}"#)
    }

    private func reply(_ id: String, _ extra: String = "") throws -> ChatMessage {
        try message(#"{"id": "\#(id)", "role": "assistant", "content": "answer \#(id)"\#(extra)}"#)
    }

    func testReasonsAreThePCs() {
        XCTAssertEqual(MessageRules.reasons, ["Not true", "Didn't do what I asked", "Too long", "Too short", "Should have searched the web", "Hard to follow", "Other"])
        XCTAssertEqual(MessageRules.maxNote, 500)
    }

    func testEditableInThePersonsOwnChatsOnly() {
        XCTAssertTrue(MessageRules.editable(chatId: "c1", kind: ""))
        XCTAssertFalse(MessageRules.editable(chatId: "c1", kind: "thread"))
        XCTAssertFalse(MessageRules.editable(chatId: "c1", kind: "project-chat"))
        XCTAssertFalse(MessageRules.editable(chatId: nil, kind: ""))
        XCTAssertFalse(MessageRules.editable(chatId: "", kind: ""))
    }

    func testArchitectNotesAreNotThePersons() throws {
        XCTAssertTrue(MessageRules.ownMessage(try user("u1")))
        XCTAssertFalse(MessageRules.ownMessage(try user("u1", #", "via": "architect:task""#)))
        XCTAssertFalse(MessageRules.ownMessage(try reply("a1")))
    }

    func testVersions() throws {
        XCTAssertNil(MessageRules.versions(try user("u1")))
        XCTAssertNil(MessageRules.versions(try user("u1", #", "versionCount": 1, "version": 0"#)))
        XCTAssertEqual(MessageRules.versions(try user("u1", #", "versionCount": 3, "version": 0"#)), MessageRules.Versions(count: 3, index: 0))
        XCTAssertEqual(MessageRules.versions(try user("u1", #", "versionCount": 3"#)), MessageRules.Versions(count: 3, index: 2))
        XCTAssertEqual(MessageRules.versions(try user("u1", #", "versionCount": 3, "version": 7"#)), MessageRules.Versions(count: 3, index: 2))
        XCTAssertEqual(MessageRules.Versions(count: 3, index: 1).text, "2 / 3")
        XCTAssertEqual(MessageRules.Versions(count: 3, index: 1).label, "Version 2 of 3")
    }

    func testReactionReadSafelyAndSentInThePCsShape() throws {
        XCTAssertNil(MessageRules.reaction(try reply("a1")))
        XCTAssertNil(MessageRules.reaction(try reply("a1", #", "reaction": {"value": "sideways"}"#)))
        let down = MessageRules.reaction(try reply("a1", #", "reaction": {"value": "down", "reasons": ["Too long", "made up"], "note": "Shorter"}"#))
        XCTAssertEqual(down, Reaction(value: "down", reasons: ["Too long"], note: "Shorter"))
        let up = MessageRules.reaction(try reply("a1", #", "reaction": {"value": "up", "reasons": ["Too long"]}"#))
        XCTAssertEqual(up, Reaction(value: "up", reasons: [], note: ""))

        XCTAssertEqual(MessageRules.reactionBody(value: "down", reasons: ["Other", "Too long", "nonsense"], note: "  Be brief.  "),
                       ReactionRequest(value: "down", reasons: ["Too long", "Other"], note: "Be brief."))
        XCTAssertEqual(MessageRules.reactionBody(value: "up", reasons: ["Too long"]), ReactionRequest(value: "up"))
        XCTAssertEqual(MessageRules.reactionBody(value: "up", note: String(repeating: "x", count: 600)).note?.count, MessageRules.maxNote)
        XCTAssertEqual(MessageRules.reactionBody(value: ""), ReactionRequest(value: nil))
        XCTAssertEqual(MessageRules.reactionBody(value: "sideways"), ReactionRequest(value: nil))
        // Taking a rating back sends no value (the PC reads a missing value as none).
        let json = String(decoding: try JSON.encode(MessageRules.reactionBody(value: "")), as: UTF8.self)
        XCTAssertFalse(json.contains("up") || json.contains("down"), json)
    }

    func testDeletingSaysWhatGoes() throws {
        let messages = [try user("u1"), try reply("a1"), try user("u2")]
        XCTAssertEqual(MessageRules.deleteText(messages: messages, message: messages[0]), MessageRules.Words.deleteUser)
        XCTAssertEqual(MessageRules.deleteText(messages: messages, message: messages[2]), MessageRules.Words.deleteUserAlone)
        XCTAssertEqual(MessageRules.deleteText(messages: messages, message: messages[1]), MessageRules.Words.deleteReply)
        XCTAssertEqual(MessageRules.deleteText(messages: messages, message: try user("u1", #", "versionCount": 2, "version": 1"#)), MessageRules.Words.deleteVersion)
    }

    func testWhatStaysWhileThePCDeletes() throws {
        let messages = [try user("u1"), try reply("a1"), try reply("a2"), try user("u2"), try reply("a3")]
        XCTAssertEqual(MessageRules.without(messages[0], in: messages).map(\.id), ["u2", "a3"])
        XCTAssertEqual(MessageRules.without(messages[2], in: messages).map(\.id), ["u1", "a1", "u2", "a3"])
        XCTAssertEqual(MessageRules.without(messages[3], in: messages).map(\.id), ["u1", "a1", "a2"])
        XCTAssertEqual(MessageRules.without(try user("gone"), in: messages).map(\.id), ["u1", "a1", "a2", "u2", "a3"])
        let forked = [try user("u1", #", "versionCount": 2, "version": 1"#), try reply("a1")]
        XCTAssertEqual(MessageRules.without(forked[0], in: forked).map(\.id), ["u1", "a1"]) // the PC decides
        XCTAssertEqual(MessageRules.askedBy(messages[2], in: messages)?.id, "u1")
        XCTAssertEqual(MessageRules.askedBy(messages[4], in: messages)?.id, "u2")
    }

    func testWhichActionsAMessageOffers() throws {
        typealias A = MessageRules.Actions
        func actions(_ m: ChatMessage, kind: String = "", live: Bool = false, newest: Bool = false) -> A {
            MessageRules.actions(for: m, chatId: "c1", kind: kind, live: live, newest: newest)
        }
        XCTAssertEqual(actions(try user("u1")), A(copy: true, edit: true, react: false, retry: false, delete: true, versions: false))
        XCTAssertEqual(actions(try user("u1"), live: true), A(copy: true))
        XCTAssertTrue(actions(try user("u1", #", "versionCount": 2, "version": 0"#)).versions)
        XCTAssertEqual(actions(try user("u1"), kind: "thread"), A(copy: true))
        XCTAssertEqual(actions(try user("u1", #", "via": "architect:task""#)), A())
        XCTAssertFalse(actions(ChatMessage.localUser(text: "Hi", images: [])).edit) // not saved on the PC yet

        XCTAssertEqual(actions(try reply("a1")), A(copy: true, edit: false, react: true, retry: true, delete: true, versions: false))
        XCTAssertEqual(actions(try reply("a1", #", "pending": true"#)), A())
        XCTAssertFalse(actions(try reply("local-1")).react)
        XCTAssertEqual(actions(try reply("a1"), live: true), A(copy: true, react: true))
        // In a thread: only the newest reply can be retried, and a rating is still welcome.
        XCTAssertEqual(actions(try reply("a1"), kind: "thread"), A(copy: true, react: true))
        XCTAssertTrue(actions(try reply("a1"), kind: "thread", newest: true).retry)
        // A reply that failed has nothing to copy or rate, but can be retried.
        let failed = try message(#"{"id": "a9", "role": "assistant", "content": "", "error": "It failed."}"#)
        XCTAssertEqual(actions(failed), A(copy: false, edit: false, react: false, retry: true, delete: true, versions: false))
    }

    func testNewFieldsDecode() throws {
        let m = try message(#"{"id": "u1", "role": "user", "content": "Hi", "spoken": true, "versionCount": 2, "version": 0}"#)
        XCTAssertTrue(m.spoken)
        XCTAssertEqual(m.versionCount, 2)
        XCTAssertEqual(m.version, 0)
        let old = try message(#"{"id": "a1", "role": "assistant", "content": "Hi"}"#)
        XCTAssertFalse(old.spoken)
        XCTAssertEqual(old.versionCount, 0)
        XCTAssertNil(old.reaction)
        let answer = try JSON.decode(ReactionAnswer.self, from: Data(#"{"message": {"id": "a1", "role": "assistant", "content": "Hi", "reaction": {"value": "up"}}}"#.utf8))
        XCTAssertEqual(answer.message?.reaction?.value, "up")
    }
}
