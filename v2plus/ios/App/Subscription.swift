import Foundation
import Network

enum Subscription {
    static func source(_ input: String) -> URL? {
        let cleaned = input.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: #"[\u200B-\u200F\u202A-\u202E\uFEFF]"#, with: "", options: .regularExpression)
        guard cleaned.lowercased().hasPrefix("https://"),
              var parts = URLComponents(string: cleaned), parts.host?.isEmpty == false,
              parts.user == nil, parts.password == nil else { return nil }
        parts.scheme = "https"
        parts.fragment = nil
        let path = parts.percentEncodedPath
        if path.hasSuffix("/info") || path.hasSuffix("/info/") {
            parts.percentEncodedPath = String(path.dropLast(path.hasSuffix("/") ? 6 : 5))
        }
        return parts.url
    }

    static func fetch(_ url: URL, quality: Bool) async throws -> Feed {
        guard let url = source(url.absoluteString) else { throw URLError(.badURL) }
        var last: Error = URLError(.cannotParseResponse)
        let agents = ["v2rayNG/1.9.5", "v2rayN/6.45", "Hiddify/2.5.7"]
        for agent in agents {
            try Task.checkCancellation()
            do { return try await load(url, quality: quality, agent: agent) }
            catch { last = error }
        }
        if Grant.trusted(url) {
            try Task.checkCancellation()
            return try await load(url, quality: quality, agent: "Mozilla/5.0", useCopy: true)
        }
        throw last
    }

    private static func load(_ url: URL, quality: Bool, agent: String, useCopy: Bool = false) async throws -> Feed {
        let trusted = Grant.trusted(url)
        var target = url
        if trusted && useCopy, var parts = URLComponents(url: url, resolvingAgainstBaseURL: false) {
            var items = parts.queryItems ?? []
            items.removeAll { $0.name == "raw" }
            items.append(URLQueryItem(name: "raw", value: "1"))
            parts.queryItems = items
            target = parts.url ?? url
        }
        var request = URLRequest(url: target, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 20)
        request.setValue(agent, forHTTPHeaderField: "User-Agent")
        if trusted {
            if useCopy { request.setValue("copy", forHTTPHeaderField: "X-Astra-Sub") }
            request.setValue("v2Plus/1.1", forHTTPHeaderField: "X-V2Plus-Client")
            if quality {
                request.setValue("3", forHTTPHeaderField: "X-V2Plus-Quality")
                request.setValue("auto", forHTTPHeaderField: "X-V2Plus-Network")
            }
        }
        let session = URLSession(configuration: .ephemeral)
        defer { session.finishTasksAndInvalidate() }
        let (stream, response) = try await session.bytes(for: request, delegate: trusted ? NoRedirect() : nil)
        guard let http = response as? HTTPURLResponse, http.statusCode == 200,
              http.url?.scheme == "https" else { throw URLError(.badServerResponse) }
        var bytes = Data()
        for try await byte in stream {
            guard bytes.count < 4194304 else { throw URLError(.dataLengthExceedsMaximum) }
            bytes.append(byte)
        }
        func header(_ key: String) -> String? { http.value(forHTTPHeaderField: key) }
        var grant: Grant?
        if trusted, quality, let raw = header("x-astra-quality-url"), let endpoint = URL(string: raw),
           let token = header("x-astra-quality-grant") {
            let item = Grant(endpoint: endpoint, token: token)
            if item.valid { grant = item }
        }
        let routes = Feed.parse(String(decoding: bytes, as: UTF8.self), signed: trusted) { line in
            line.withCString { VPValid($0) == 1 }
        }
        guard !routes.isEmpty else { throw URLError(.cannotParseResponse) }
        var title = header("profile-title")
        if let value = title, value.lowercased().hasPrefix("base64:") {
            title = Data(base64Encoded: String(value.dropFirst(7))).flatMap { String(data: $0, encoding: .utf8) }
        }
        var feed = Feed(id: UUID(), source: url.absoluteString, routes: routes, grant: grant, title: title,
                    traffic: Traffic(header("subscription-userinfo")), refreshed: Date())
        feed.separateNotices()
        guard !feed.routes.isEmpty else { throw URLError(.cannotParseResponse) }
        return feed
    }

    static func send(_ requests: [URLRequest], watch: NetworkWatch, revision: Int,
                     transport: ((URLRequest) async -> Int?)? = nil) async -> Bool {
        let session = URLSession(configuration: .ephemeral, delegate: NoRedirect(), delegateQueue: nil)
        defer { session.finishTasksAndInvalidate() }
        for (index, request) in requests.enumerated() {
            if index > 0 { try? await Task.sleep(nanoseconds: 2_200_000_000) }
            var accepted = false
            for attempt in 0..<5 {
                guard let url = request.url, let auth = request.value(forHTTPHeaderField: "Authorization"),
                      auth.hasPrefix("Bearer "), Grant(endpoint: url, token: String(auth.dropFirst(7))).valid,
                      !Task.isCancelled, watch.revision == revision,
                      UserDefaults.standard.bool(forKey: "reports") else { return false }
                let status: Int?
                if let transport {
                    status = await transport(request)
                } else {
                    status = await Quality.sendOnce(request, session: session)
                }
                if let status {
                    if status == 204 { accepted = true; break }
                    if status < 500 && status != 429 { return false }
                }
                if attempt < 4 { try? await Task.sleep(nanoseconds: UInt64(attempt+1)*2_500_000_000) }
            }
            if !accepted { return false }
        }
        return true
    }
}
