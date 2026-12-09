import Foundation

/// Tolerant decoding helpers: a missing key, a null or a value of an unexpected type never
/// fails the whole object; the field falls back to its default instead.
extension KeyedDecodingContainer {
    func value<T: Decodable>(_ key: Key, default fallback: T) -> T {
        if let decoded = try? decodeIfPresent(T.self, forKey: key) {
            return decoded
        }
        return fallback
    }

    func maybe<T: Decodable>(_ key: Key) -> T? {
        if let decoded = try? decodeIfPresent(T.self, forKey: key) {
            return decoded
        }
        return nil
    }

    /// Reads an ISO 8601 date string (with or without fractional seconds).
    func date(_ key: Key) -> Date? {
        let raw: String? = maybe(key)
        return ISODate.parse(raw)
    }

    /// A list where every element is read on its own: an element that can't be read is left out,
    /// and a value that isn't a list at all (a string, an object, null) is an empty list. One bad
    /// step or source never costs the message.
    func list<T: Decodable>(_ key: Key) -> [T] {
        guard let items = try? decodeIfPresent([Lossy<T>].self, forKey: key) else { return [] }
        return items.compactMap { $0.value }
    }

    /// As `list`, but nil when the key is missing or isn't a list (for "absent means not known").
    func optionalList<T: Decodable>(_ key: Key) -> [T]? {
        guard let items = try? decodeIfPresent([Lossy<T>].self, forKey: key) else { return nil }
        return items.compactMap { $0.value }
    }
}

/// One element of a list, read without failing the list: nil when it can't be read.
struct Lossy<Value: Decodable>: Decodable {
    let value: Value?

    init(from decoder: Decoder) throws {
        value = try? Value(from: decoder)
    }
}

/// ISO 8601 parsing that accepts what Python's `datetime.isoformat()` produces: with or without
/// fractional seconds (any number of digits), with "Z", "+00:00" or no zone (taken as UTC).
enum ISODate {
    private static let withFraction: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    private static let withoutFraction: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter
    }()

    static func parse(_ raw: String?) -> Date? {
        guard let raw else { return nil }
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.isEmpty { return nil }
        if let date = withFraction.date(from: text) { return date }
        if let date = withoutFraction.date(from: text) { return date }
        let normalized = normalize(text)
        if let date = withFraction.date(from: normalized) { return date }
        return withoutFraction.date(from: normalized)
    }

    /// Uses "T" as the separator, trims fractional seconds to milliseconds and adds "Z" when the
    /// string has no time zone.
    private static func normalize(_ text: String) -> String {
        var body = text.replacingOccurrences(of: " ", with: "T")
        var zone = "Z"
        if body.hasSuffix("Z") || body.hasSuffix("z") {
            body.removeLast()
        } else if let range = body.range(of: "[+-][0-9]{2}:?[0-9]{2}$", options: .regularExpression) {
            zone = String(body[range])
            body.removeSubrange(range)
        }
        if let dot = body.firstIndex(of: ".") {
            let digits = body[body.index(after: dot)...].filter { $0.isNumber }
            var millis = String(digits.prefix(3))
            while millis.count < 3 { millis.append("0") }
            body = String(body[..<dot]) + "." + millis
        }
        return body + zone
    }
}

/// JSON helpers shared by the API client.
enum JSON {
    static func encode<T: Encodable>(_ value: T) throws -> Data {
        try JSONEncoder().encode(value)
    }

    static func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        try JSONDecoder().decode(type, from: data)
    }
}
