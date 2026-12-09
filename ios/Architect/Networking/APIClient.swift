import Foundation

/// Errors shown to the user, in plain English.
enum APIError: LocalizedError, Equatable {
    case unreachable
    case insecureConnection
    case unauthorized
    case invalidAddress
    case invalidResponse
    case server(status: Int, message: String)

    var errorDescription: String? {
        switch self {
        case .unreachable:
            return "Can't reach your PC. Is it on and awake, Architect running and Tailscale on?"
        case .insecureConnection:
            return "Your iPhone blocked this address because it isn't secure. Use the https:// address shown in Architect → Settings → Connect iPhone."
        case .unauthorized:
            return "Architect on your PC doesn't recognise this iPhone anymore. Pair it again with a new code."
        case .invalidAddress:
            return "That doesn't look like a server address. It usually looks like https://your-pc.tailnet.ts.net"
        case .invalidResponse:
            return "Architect sent an answer this app doesn't understand. Make sure Architect on your PC is up to date."
        case .server(_, let message):
            if message.isEmpty {
                return "Something went wrong on your PC. Please try again in a moment."
            }
            return message
        }
    }

    var statusCode: Int? {
        if case .server(let status, _) = self { return status }
        return nil
    }
}

/// Talks to the Architect server (docs/API.md) with `Authorization: Bearer <token>`.
///
/// The token is the only credential and lives in the Keychain. Cookies are switched off: the
/// server also sets the token as a cookie when a device pairs (that is how the web app signs in),
/// and a cookie kept here would outlive a sign-out that couldn't reach the PC. Pairing again is
/// then refused, because the PC takes the request for one from a signed-in web page.
actor APIClient {
    let baseURL: URL
    let token: String?
    private let session: URLSession
    private let streamSession: URLSession

    init(baseURL: URL, token: String?) {
        self.baseURL = baseURL
        self.token = token

        let config = URLSessionConfiguration.default
        APIClient.refuseCookies(config)
        config.timeoutIntervalForRequest = 30
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.urlCache = nil
        config.waitsForConnectivity = false
        self.session = URLSession(configuration: config)

        // Event streams stay open for a long time; the server sends a ping every 20 s.
        let streamConfig = URLSessionConfiguration.default
        APIClient.refuseCookies(streamConfig)
        streamConfig.timeoutIntervalForRequest = 75
        streamConfig.timeoutIntervalForResource = 60 * 60 * 24
        streamConfig.requestCachePolicy = .reloadIgnoringLocalCacheData
        streamConfig.urlCache = nil
        self.streamSession = URLSession(configuration: streamConfig)
    }

    // MARK: Requests

    /// GET and decode. Retries once after a short pause when the PC can't be reached, because iOS
    /// may refuse the very first local-network request while it asks for permission.
    func get<T: Decodable>(_ type: T.Type, _ path: String) async throws -> T {
        do {
            let data = try await perform("GET", path, body: nil)
            return try APIClient.decode(type, data)
        } catch APIError.unreachable {
            try await Task.sleep(nanoseconds: 800_000_000)
            let data = try await perform("GET", path, body: nil)
            return try APIClient.decode(type, data)
        }
    }

    /// Sends a JSON body and decodes the JSON answer.
    func send<T: Decodable, Body: Encodable>(_ type: T.Type, _ method: String, _ path: String, body: Body) async throws -> T {
        let encoded = try JSON.encode(body)
        let data = try await perform(method, path, body: encoded)
        return try APIClient.decode(type, data)
    }

    /// Sends a JSON body and ignores the answer (for 202 responses).
    func call<Body: Encodable>(_ method: String, _ path: String, body: Body) async throws {
        let encoded = try JSON.encode(body)
        _ = try await perform(method, path, body: encoded)
    }

    /// Sends a request without a meaningful body and ignores the answer. `timeout` (seconds)
    /// shortens the wait for a request that isn't worth 30 seconds, such as signing out.
    /// Every method but GET carries the JSON body `{}`: the gateway wants a JSON content type on
    /// POST, PUT, PATCH and DELETE, even when there is nothing to send (docs/API.md).
    func call(_ method: String, _ path: String, timeout: TimeInterval? = nil) async throws {
        let body: Data? = method == "GET" ? nil : Data("{}".utf8)
        _ = try await perform(method, path, body: body, timeout: timeout)
    }

    /// Sends a large JSON body kept in a file (a project file as base64, see `UploadBody`) and
    /// reports how much of it went out (0...1, on a background queue). URLSession reads the file
    /// as it sends it and sets Content-Length from its size. Waits up to 5 minutes; cancelling the
    /// task cancels it.
    func upload<T: Decodable>(_ type: T.Type, _ path: String, file: URL, progress: @escaping @Sendable (Double) -> Void) async throws -> T {
        var request = try makeRequest("POST", path, body: nil, accept: "application/json")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.timeoutInterval = 300
        let delegate = UploadProgress(report: progress)
        let result: (Data, URLResponse)
        do {
            result = try await session.upload(for: request, fromFile: file, delegate: delegate)
        } catch {
            throw APIClient.map(error)
        }
        try APIClient.check(result.1, data: result.0)
        return try APIClient.decode(type, result.0)
    }

    /// Sends a JSON body and returns the answer as it is: POST /api/speech answers with a WAV file.
    func bytes<Body: Encodable>(_ method: String, _ path: String, body: Body, accept: String) async throws -> Data {
        let encoded = try JSON.encode(body)
        return try await perform(method, path, body: encoded, accept: accept)
    }

    private func perform(_ method: String, _ path: String, body: Data?, timeout: TimeInterval? = nil,
                         accept: String = "application/json") async throws -> Data {
        var request = try makeRequest(method, path, body: body, accept: accept)
        if let timeout {
            request.timeoutInterval = timeout
        }
        let result: (Data, URLResponse)
        do {
            result = try await session.data(for: request)
        } catch {
            throw APIClient.map(error)
        }
        try APIClient.check(result.1, data: result.0)
        return result.0
    }

    // MARK: Server-Sent Events

    /// Opens an SSE endpoint and yields the payload of every `data:` line; each one is a complete
    /// event (see `SSELineParser`, which also explains why this doesn't use `bytes.lines`).
    nonisolated func events(_ path: String) -> AsyncThrowingStream<String, Error> {
        let session = streamSession
        let prepared = Result { try makeRequest("GET", path, body: nil, accept: "text/event-stream") }
        return AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    let request = try prepared.get()
                    let (bytes, response) = try await session.bytes(for: request)
                    try APIClient.check(response, data: nil)
                    var parser = SSELineParser()
                    for try await byte in bytes {
                        if let payload = parser.consume(byte) {
                            continuation.yield(payload)
                        }
                    }
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: APIClient.map(error))
                }
            }
            continuation.onTermination = { _ in
                task.cancel()
            }
        }
    }

    /// Cancels everything this client has in flight (used when signing out).
    nonisolated func invalidate() {
        session.invalidateAndCancel()
        streamSession.invalidateAndCancel()
    }

    // MARK: Cookies

    private static func refuseCookies(_ config: URLSessionConfiguration) {
        config.httpCookieStorage = nil
        config.httpShouldSetCookies = false
        config.httpCookieAcceptPolicy = .never
    }

    /// Deletes the cookies version 1.0.0 of the app let the system keep (a copy of the device
    /// token, outside the Keychain). The app never uses cookies, so everything in its store goes.
    static func forgetCookies() {
        let storage = HTTPCookieStorage.shared
        for cookie in storage.cookies ?? [] {
            storage.deleteCookie(cookie)
        }
    }

    // MARK: Helpers

    private nonisolated func makeRequest(_ method: String, _ path: String, body: Data?, accept: String) throws -> URLRequest {
        guard let url = URL(string: baseURL.absoluteString + path) else {
            throw APIError.invalidAddress
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.setValue(accept, forHTTPHeaderField: "Accept")
        if let token, !token.isEmpty {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        if let body {
            request.httpBody = body
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        return request
    }

    static func decode<T: Decodable>(_ type: T.Type, _ data: Data) throws -> T {
        do {
            return try JSON.decode(type, from: data)
        } catch {
            throw APIError.invalidResponse
        }
    }

    static func check(_ response: URLResponse, data: Data?) throws {
        guard let http = response as? HTTPURLResponse else {
            throw APIError.invalidResponse
        }
        let status = http.statusCode
        if (200..<300).contains(status) { return }
        if status == 401 { throw APIError.unauthorized }
        var message = ""
        if let data, let body = try? JSON.decode(ErrorBody.self, from: data) {
            message = body.error
        }
        throw APIError.server(status: status, message: message)
    }

    /// Turns URLSession errors into friendly ones; keeps cancellation recognisable. 423 (Architect is
    /// controlling the PC) is an ordinary error: the PC's sentence says what to do.
    static func map(_ error: Error) -> Error {
        if error is CancellationError { return error }
        if let apiError = error as? APIError { return apiError }
        if let urlError = error as? URLError {
            switch urlError.code {
            case .cancelled:
                return CancellationError()
            case .appTransportSecurityRequiresSecureConnection:
                return APIError.insecureConnection
            default:
                return APIError.unreachable
            }
        }
        return APIError.unreachable
    }
}

/// Reports the progress of one upload task (URLSession calls it on its own queue).
private final class UploadProgress: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    private let report: @Sendable (Double) -> Void

    init(report: @escaping @Sendable (Double) -> Void) {
        self.report = report
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didSendBodyData bytesSent: Int64,
                    totalBytesSent: Int64, totalBytesExpectedToSend: Int64) {
        guard totalBytesExpectedToSend > 0 else { return }
        report(min(1, max(0, Double(totalBytesSent) / Double(totalBytesExpectedToSend))))
    }
}
