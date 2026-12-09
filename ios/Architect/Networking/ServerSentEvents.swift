import Foundation

/// Splits a Server-Sent Events byte stream into the payloads of its `data:` lines.
///
/// A line ends at LF only (a CR just before it is dropped), which is what Architect sends.
/// Foundation's `AsyncLineSequence` (`bytes.lines`) must not be used for this: it also ends a
/// line at U+0085, U+2028 and U+2029, and JSON may carry those characters unescaped inside a
/// string. A reply that contained one was cut in two, neither half could be decoded, and the
/// chat stayed on "writing" for good.
///
/// Every `data:` line is one complete event (the server sends single-line JSON events).
/// Comments (`: ping`), `event:` lines and the blank lines between events are skipped.
struct SSELineParser {
    private static let dataPrefix = Array("data:".utf8)
    private var line: [UInt8] = []

    /// Takes the next byte of the stream. Returns a payload when that byte ends a `data:` line.
    mutating func consume(_ byte: UInt8) -> String? {
        if byte != 0x0A {
            line.append(byte)
            return nil
        }
        let payload = SSELineParser.payload(of: line)
        line.removeAll(keepingCapacity: true)
        return payload
    }

    /// The payload of one line (given without its LF), or nil when it isn't a `data:` line.
    static func payload(of line: [UInt8]) -> String? {
        var bytes = line[...]
        if bytes.last == 0x0D {
            bytes = bytes.dropLast()
        }
        guard bytes.starts(with: dataPrefix) else { return nil }
        bytes = bytes.dropFirst(dataPrefix.count)
        if bytes.first == 0x20 {
            bytes = bytes.dropFirst()
        }
        return String(decoding: bytes, as: UTF8.self)
    }
}
