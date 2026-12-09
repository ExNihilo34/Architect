import Foundation

/// Cleans up what people type (or scan) as the server address and the pairing code.
enum ServerAddress {
    /// Architect's port on the PC (the web app and API).
    static let defaultPort = 8686

    /// Normalises a server address to `scheme://host[:port]`:
    /// * removes spaces, any `#pair=` fragment, path, query and trailing slashes;
    /// * adds `https://` when no scheme is given, except for addresses that only work over plain
    ///   HTTP (IP addresses, `.local` names, single-word names, port 8686), which get `http://`
    ///   and, when no port was typed, Architect's port 8686.
    static func normalize(_ input: String) -> URL? {
        var text = input.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.isEmpty { return nil }

        var scheme = ""
        let lower = text.lowercased()
        if lower.hasPrefix("https://") {
            scheme = "https"
            text = String(text.dropFirst(8))
        } else if lower.hasPrefix("http://") {
            scheme = "http"
            text = String(text.dropFirst(7))
        }

        if let cut = text.firstIndex(where: { $0 == "/" || $0 == "?" || $0 == "#" }) {
            text = String(text[..<cut])
        }
        text = text.trimmingCharacters(in: .whitespaces)
        if text.isEmpty || text.contains(" ") { return nil }

        if scheme.isEmpty {
            let plain = prefersPlainHTTP(authority: text)
            scheme = plain ? "http" : "https"
            let hasPort = text.hasPrefix("[") ? text.contains("]:") : text.contains(":")
            if plain && !hasPort {
                // `100.101.102.103` or `my-pc` means Architect itself, not a web server on port 80.
                text += ":\(defaultPort)"
            }
        }
        guard let url = URL(string: "\(scheme)://\(text)"), let host = url.host, !host.isEmpty else {
            return nil
        }
        return url
    }

    /// Splits a scanned QR payload such as `https://pc.tailnet.ts.net/#pair=ABCD-EFGH` into the
    /// server address and the pairing code. Either part may be missing.
    static func parsePairing(_ payload: String) -> (server: String?, code: String?) {
        let text = payload.trimmingCharacters(in: .whitespacesAndNewlines)
        if let range = text.range(of: "#pair=") {
            let server = String(text[..<range.lowerBound])
            var code = String(text[range.upperBound...])
            if let end = code.firstIndex(where: { $0 == "&" || $0 == "/" || $0 == "?" }) {
                code = String(code[..<end])
            }
            code = code.removingPercentEncoding ?? code
            let formatted = formatCode(code)
            return (server.isEmpty ? nil : server, formatted.count == 9 ? formatted : nil)
        }
        let compact = text.filter { !$0.isWhitespace && $0 != "-" }
        if compact.count == 8, compact.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber) }) {
            return (nil, formatCode(compact))
        }
        let lower = text.lowercased()
        if lower.hasPrefix("http://") || lower.hasPrefix("https://") {
            return (text, nil)
        }
        return (nil, nil)
    }

    /// Formats a pairing code as `ABCD-EFGH` (upper case, letters and digits only, dash added).
    static func formatCode(_ input: String) -> String {
        let characters = input.uppercased().filter { $0.isASCII && ($0.isLetter || $0.isNumber) }
        let limited = String(characters.prefix(8))
        if limited.count > 4 {
            return String(limited.prefix(4)) + "-" + String(limited.dropFirst(4))
        }
        return limited
    }

    private static func prefersPlainHTTP(authority: String) -> Bool {
        var host = authority.lowercased()
        var port = ""
        if host.hasPrefix("[") {
            return true // IPv6 literal
        }
        if let colon = host.lastIndex(of: ":") {
            port = String(host[host.index(after: colon)...])
            host = String(host[..<colon])
        }
        if port == String(defaultPort) { return true }
        if host == "localhost" || host.hasSuffix(".local") { return true }
        if !host.contains(".") { return true }
        return isIPv4(host)
    }

    private static func isIPv4(_ host: String) -> Bool {
        let parts = host.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4 else { return false }
        for part in parts {
            guard let value = Int(part), value >= 0, value <= 255 else { return false }
        }
        return true
    }
}
