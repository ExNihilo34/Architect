import Foundation
import XCTest
@testable import Architect

/// The JSON fixtures in ArchitectTests/Fixtures. Most are exported from the PC side with
/// `tools/ui_preview.py --export-fixtures <dir>` (the search reply, its stream, the damaged
/// variants, the projects); `status_*.json`, `chat_queue.json`, `queue_events.json` and
/// `queue_response.json` are written by hand after docs/API.md (see docs/dev/IOS.md).
enum Fixture {
    private final class Token {}

    static func data(_ name: String, file: StaticString = #filePath, line: UInt = #line) throws -> Data {
        let bundle = Bundle(for: Token.self)
        // Copied into the test bundle (at its top, or in a Fixtures folder); else read from the
        // source folder next to this file (the simulator can read the Mac's files).
        var url = bundle.url(forResource: name, withExtension: "json")
            ?? bundle.url(forResource: name, withExtension: "json", subdirectory: "Fixtures")
        if url == nil {
            let source = URL(fileURLWithPath: "\(file)")
                .deletingLastPathComponent()
                .appendingPathComponent("Fixtures")
                .appendingPathComponent("\(name).json")
            if FileManager.default.fileExists(atPath: source.path) {
                url = source
            }
        }
        let found = try XCTUnwrap(url, "Fixture \(name).json is missing", file: file, line: line)
        return try Data(contentsOf: found)
    }

    static func decode<T: Decodable>(_ type: T.Type, _ name: String, file: StaticString = #filePath, line: UInt = #line) throws -> T {
        try JSON.decode(type, from: data(name, file: file, line: line))
    }
}
