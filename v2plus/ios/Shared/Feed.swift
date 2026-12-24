import Foundation

struct Route: Identifiable, Codable {
    let id: UUID
    let link: String
    var proof: String?
    var pinned: Bool?
    var metric: Metric?
    var alias: String?
    var scheme: String { String(link.prefix(while: { $0 != ":" })).uppercased() }
    var label: String {
        if let alias, !alias.isEmpty { return alias }
        if let fragment = link.split(separator: "#", maxSplits: 1).dropFirst().first, !fragment.isEmpty {
            return String(fragment).removingPercentEncoding ?? "VPN"
        }
        if let name = vmessFields?["ps"] as? String, !name.isEmpty { return name }
        return String(link.prefix(while: { $0 != ":" })).uppercased() + " · " + id.uuidString.prefix(5)
    }
}

struct Feed: Codable, Identifiable {
    let id: UUID
    var source: String?
    var routes: [Route]
    var grant: Grant?
    var title: String?
    var traffic: Traffic?
    var refreshed: Date?
    var notices: [String]?

    // Legacy feeds used reserved .invalid domains to carry panel messages.
    @discardableResult
    mutating func separateNotices() -> Bool {
        guard source != nil else { return false }
        let banners = routes.filter {
            URLComponents(string: $0.link)?.host?.lowercased().hasSuffix(".invalid") == true
        }
        guard !banners.isEmpty else { return false }
        let ids = Set(banners.map(\.id))
        routes.removeAll { ids.contains($0.id) }
        notices = banners.prefix(3).compactMap { route in
            guard let text = URLComponents(string: route.link)?.fragment, !text.isEmpty else { return nil }
            let key = text.lowercased().filter { $0.isLetter || $0.isNumber }
            if ["آپدیت","بروزرسانی","بهروزرسانی","اتمامحجم","منقضی","غیرفعال","expired","quotaexceeded","lastupdated"].contains(where: key.contains) { return text }
            if banners.count == 3 && route.id != banners.last?.id { return nil }
            return key.contains("configplus") || key.contains("کانفیگپلاس") ? nil : text
        }
        return true
    }
    var name: String { title ?? source.flatMap { URL(string: $0)?.host } ?? "کانفیگ دستی" }

    static func parse(_ body: String, signed: Bool = false, valid: (String) -> Bool) -> [Route] {
        var text = body.trimmingCharacters(in: .whitespacesAndNewlines)
        if !text.hasPrefix("{"), !text.hasPrefix("["), !text.contains("://") {
            var b64 = text.filter { !$0.isWhitespace }.replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
            b64 += String(repeating: "=", count: (4 - b64.count % 4) % 4)
            guard let data = Data(base64Encoded: b64), let plain = String(data: data, encoding: .utf8) else { return [] }
            text = plain.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if text.hasPrefix("{") || text.hasPrefix("[") {
            text = xrayLinks(text).joined(separator: "\n")
        }
        var seen = Set<String>()
        return text.split(whereSeparator: { $0.isNewline }).compactMap {
            var line = $0.trimmingCharacters(in: .whitespaces)
            var proof: String?
            if signed, let marker = line.range(of: #"~astra-q2\.[A-Za-z0-9_-]{1,768}\.[a-f0-9]{32}$"#, options: .regularExpression) {
                proof = String(line[marker].dropFirst(10))
                line.removeSubrange(marker)
                if line.last == "#" { line.removeLast() }
            }
            guard line.utf8.count < 32768, !line.utf8.contains(0), seen.insert(line).inserted, valid(line) else { return nil }
            return Route(id: UUID(), link: line, proof: proof)
        }
    }
}

extension Route {
    private var vmessFields: [String: Any]? {
        guard scheme == "VMESS", !link.contains("@") else { return nil }
        var body = String(link.dropFirst(8).prefix { $0 != "#" }).replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
        body += String(repeating: "=", count: (4-body.count%4)%4)
        guard let data = Data(base64Encoded: body) else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }
    var protocolLine: String {
        let vm = vmessFields
        let query = URLComponents(string: link)?.queryItems
        let transport = query?.first { $0.name == "type" }?.value ?? vm?["net"] as? String
        let security = query?.first { $0.name == "security" }?.value ?? vm?["tls"] as? String
        return [scheme, transport, security].compactMap { $0?.uppercased() }
            .filter { !$0.isEmpty && $0 != "NONE" && $0.count <= 20 }.joined(separator: " · ")
    }
    func flag(for result: Metric?) -> String? {
        if let code = result?.exitCode, code != "IR", code.utf8.count == 2,
           code.utf8.allSatisfy({ (65...90).contains($0) }) {
            return code.unicodeScalars.map { String(UnicodeScalar($0.value + 127397)!) }.joined()
        }
        let flags = label.filter { $0.unicodeScalars.count == 2 && $0.unicodeScalars.allSatisfy { (127462...127487).contains($0.value) } }
        if let flag = flags.first(where: { $0 != "🇮🇷" }) { return String(flag) }
        return nil
    }
}


extension Route {
    static func ordered(_ routes: [Route], live: [UUID: Metric], sortByQuality: Bool) -> [Route] {
        routes.sorted { lhs, rhs in
            if (lhs.pinned == true) != (rhs.pinned == true) {
                return lhs.pinned == true
            }
            guard sortByQuality else { return false }
            let left = live[lhs.id] ?? lhs.metric
            let right = live[rhs.id] ?? rhs.metric
            return (left?.score ?? .max) < (right?.score ?? .max)
        }
    }
}

// Import only the VLESS route. Listeners, DNS and routing remain under app control.
extension Feed {
    private static func xrayLinks(_ text: String) -> [String] {
        typealias Object = [String: Any]
        guard text.utf8.count <= 4_194_304,
              let root = try? JSONSerialization.jsonObject(with: Data(text.utf8)) else { return [] }
        let profiles = (root as? [Object]) ?? (root as? Object).map { [$0] } ?? []
        var links = [String]()
        let chars = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
        func encode(_ s: String) -> String { s.addingPercentEncoding(withAllowedCharacters: chars) ?? "" }
        for profile in profiles {
            for route in profile["outbounds"] as? [Object] ?? [profile] {
                guard route["protocol"] as? String == "vless",
                      let stream = route["streamSettings"] as? Object,
                      stream["security"] as? String == "tls",
                      let network = stream["network"] as? String, ["xhttp","splithttp"].contains(network),
                      let x = (stream["xhttpSettings"] ?? stream["splithttpSettings"]) as? Object,
                      let nodes = (route["settings"] as? Object)?["vnext"] as? [Object] else { continue }
                let tls = stream["tlsSettings"] as? Object ?? [:]
                var extra = ""
                if let value = x["extra"] {
                    guard let obj = value as? Object,
                          !obj.keys.contains(where: { $0.lowercased() == "downloadsettings" }),
                          let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]) else { continue }
                    extra = String(decoding: data, as: UTF8.self)
                }
                for node in nodes {
                    guard let host = node["address"] as? String,
                          host.range(of: #"^[a-zA-Z0-9.:-]+$"#, options: .regularExpression) != nil,
                          let port = node["port"] as? Int, (1...65535).contains(port),
                          let users = node["users"] as? [Object] else { continue }
                    let address = host.contains(":") ? "[\(host)]" : host
                    let name = profile["remarks"] as? String ?? route["tag"] as? String ?? host
                    for user in users {
                        guard let id = user["id"] as? String, !id.isEmpty else { continue }
                        let sni = tls["serverName"] as? String ?? ""
                        let fields: [(String,String)] = [
                            ("type","xhttp"), ("security","tls"), ("encryption",user["encryption"] as? String ?? "none"),
                            ("flow",user["flow"] as? String ?? ""), ("sni",sni.isEmpty ? host : sni),
                            ("fp",tls["fingerprint"] as? String ?? ""), ("host",x["host"] as? String ?? ""),
                            ("mode",x["mode"] as? String ?? "auto"), ("path",x["path"] as? String ?? "/"),
                            ("alpn",(tls["alpn"] as? [String])?.joined(separator: ",") ?? ""), ("extra",extra)
                        ]
                        let query = fields.filter { !$0.1.isEmpty }.map { $0.0 + "=" + encode($0.1) }.joined(separator: "&")
                        links.append("vless://\(encode(id))@\(address):\(port)?\(query)#\(encode(name))")
                        if links.count >= 4000 { return links }
                    }
                }
            }
        }
        return links
    }
}
