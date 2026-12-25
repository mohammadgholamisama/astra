import Foundation

enum ProbeQueue {
    static let appLimit = 6
    static let tunnelLimit = 2

    static func make(limit: Int) -> OperationQueue {
        let queue = OperationQueue()
        queue.name = "v2plus.measure"
        queue.qualityOfService = .userInitiated
        queue.maxConcurrentOperationCount = limit
        return queue
    }
}

struct Metric: Codable {
    static let defaultTimeoutMS = 5000
    static var configuredTimeoutMS: Int {
        let saved = UserDefaults.standard.object(forKey: "timeoutMS") as? Int ?? defaultTimeoutMS
        return min(10000, max(3000, saved))
    }
    let ms, jitter, loss, transfer: Int
    var first: Int? = nil
    var worst: Int? = nil
    var exitCode: String? = nil
    var iranTunnel: Bool? = nil
    var usable: Bool { (1...60000).contains(ms) && (0..<50).contains(loss) && transfer > 0 }
    var initialOnly: Bool { ms > 0 && jitter == -1 && transfer == -1 && first == nil }
    var score: Int {
        if initialOnly { return ms }
        return usable ? ms + max(0, jitter) * 2 + loss * 30 + transfer / 20 : 1000000
    }
    static func probe(_ link: String, timeoutMS: Int? = nil, pingOnly: Bool = false) -> Metric {
        var data = [Int32](repeating: 0, count: 8)
        let timeout = Int32(clamping: timeoutMS ?? configuredTimeoutMS)
        if pingOnly {
            let ms = Int(link.withCString { VPFirstPing($0, timeout) })
            return Metric(ms: ms, jitter: -1, loss: ms > 0 ? 0 : 100, transfer: -1)
        }
        link.withCString { VPMeasureGeo($0, &data, timeout) }
        let bytes = [UInt8(clamping: data[6]), UInt8(clamping: data[7].magnitude)]
        let code = bytes.allSatisfy { (65...90).contains($0) } ? String(bytes: bytes, encoding: .ascii) : nil
        return Metric(ms: Int(data[0]), jitter: Int(data[1]), loss: Int(data[2]), transfer: Int(data[3]), first: Int(data[4]), worst: Int(data[5]), exitCode: code, iranTunnel: code != nil && code != "IR" && data[7] < 0)
    }
}

struct Traffic: Codable {
    let used, total, expires: Int64
    init?(_ raw: String?) {
        guard let raw else { return nil }
        var values = [String:Int64]()
        for item in raw.split(separator: ";") {
            let pair = item.split(separator: "=").map { $0.trimmingCharacters(in: .whitespaces) }
            if pair.count == 2, let value = Int64(pair[1]), value >= 0 { values[pair[0]] = value }
        }
        guard !values.isEmpty else { return nil }
        let up = values["upload"] ?? 0, down = values["download"] ?? 0
        guard up <= Int64.max - down else { return nil }
        used = up + down
        total = values["total"] ?? 0
        expires = values["expire"] ?? 0
    }
}

struct Grant: Codable {
    let endpoint: URL
    let token: String
    static func trusted(_ url: URL) -> Bool {
        url.scheme == "https" && url.host == "sub.vokqem.ir" && (url.port ?? 443) == 443 &&
        url.user == nil && url.password == nil && url.path.hasPrefix("/sub/")
    }
    var valid: Bool {
        guard endpoint.scheme == "https", endpoint.host != nil, endpoint.user == nil,
              endpoint.password == nil, endpoint.query == nil, endpoint.fragment == nil,
              endpoint.path.hasSuffix("/api/v1/sub-quality"),
              token.range(of: #"^[a-f0-9]{32}\.[0-9]{1,12}\.[a-f0-9]{64}$"#, options: .regularExpression) != nil,
              let seconds = Double(token.split(separator: ".")[1]) else { return false }
        return seconds > Date().timeIntervalSince1970
    }
}

final class NoRedirect: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

enum Quality {
    static func sendOnce(_ request: URLRequest, session: URLSession) async -> Int? {
        guard let (_, response) = try? await session.data(for: request),
              let http = response as? HTTPURLResponse else { return nil }
        return http.statusCode
    }

    static func reports(for feeds: [Feed], selected: Set<UUID>, metrics: [UUID: Metric], device: String) -> [[URLRequest]] {
        var eligible = [Feed]()
        var measured = 0
        var usable = 0
        for feed in feeds {
            guard let source = feed.source, let url = URL(string: source),
                  Grant.trusted(url), feed.grant?.valid == true else { continue }
            var seen = Set<String>()
            let routes = feed.routes.filter { route in
                guard selected.contains(route.id), let proof = route.proof else { return false }
                return seen.insert(proof).inserted
            }
            guard !routes.isEmpty else { continue }
            let values = routes.compactMap { metrics[$0.id] }
            guard values.count == routes.count else { return [] }
            measured += routes.count
            usable += values.filter(\.usable).count
            var testedFeed = feed
            testedFeed.routes = routes
            eligible.append(testedFeed)
        }
        guard measured > 0, usable * 5 >= measured else { return [] }
        return eligible.map { batches($0, metrics: metrics, device: device) }.filter { !$0.isEmpty }
    }

    static func batches(_ feed: Feed, metrics: [UUID: Metric], device: String) -> [URLRequest] {
        guard let source = feed.source, let url = URL(string: source), Grant.trusted(url),
              let grant = feed.grant, grant.valid else { return [] }
        var seen = Set<String>()
        var rows = [[String:Any]]()
        var usable = 0
        for route in feed.routes {
            guard let proof = route.proof, seen.insert(proof).inserted else { continue }
            guard let m = metrics[route.id] else { return [] }
            if m.usable { usable += 1 }
            var row: [String:Any] = ["operator":"auto", "proof":proof, "ping_ms": (1...60000).contains(m.ms) ? m.ms : -1, "loss_pct": min(100, max(0, m.loss))]
            if (0...60000).contains(m.jitter) { row["jitter_ms"] = m.jitter }
            rows.append(row)
        }
        guard !rows.isEmpty, usable * 5 >= rows.count else { return [] }
        let run = UUID().uuidString.lowercased()
        return stride(from: 0, to: rows.count, by: 100).compactMap { offset in
            let batch = Array(rows[offset..<min(offset+100,rows.count)])
            let body: [String:Any] = ["device":device, "samples":batch, "batch_id":UUID().uuidString.lowercased(),
                                      "run_id":run, "selected":rows.count, "eligible":rows.count, "measured":rows.count]
            guard let data = try? JSONSerialization.data(withJSONObject: body) else { return nil }
            var request = URLRequest(url: grant.endpoint, timeoutInterval: 8)
            request.httpMethod = "POST"
            request.httpBody = data
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.setValue("Bearer " + grant.token, forHTTPHeaderField: "Authorization")
            return request
        }
    }
}

extension Traffic {
    static func format(_ bytes: Int64) -> String {
        let units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"]
        var amount = Double(bytes)
        var index = 0
        while amount >= 1024 && index < units.count - 1 {
            amount /= 1024
            index += 1
        }
        return amount.formatted(.number.precision(.fractionLength(0...2))) + " " + units[index]
    }
}
