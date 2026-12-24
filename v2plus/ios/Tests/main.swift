import Foundation
let lines = "trojan://sample@example.org:443#First\nvless://00000000-0000-4000-8000-000000000001@example.org:443#Second"
for body in [lines, Data(lines.utf8).base64EncodedString(), lines + "\n" + lines] {
    let list = Feed.parse(body) { line in line.withCString { VPValid($0) == 1 } }
    precondition(list.count == 2 && list.first?.label == "First")
}
print("PASS: direct, Base64, duplicate removal and Swift to Go bridge")
let proof = "YWJj." + String(repeating: "a", count: 32)
let signed = Feed.parse("trojan://fake@example.org:443#First~astra-q2." + proof, signed: true) { _ in true }
precondition(signed.first?.proof == proof && signed.first?.label == "First")
let token = String(repeating: "a",count:32) + ".4102444800." + String(repeating: "b",count:64)
let grant = Grant(endpoint: URL(string:"https://panel.example/api/v1/sub-quality")!, token: token)
let routes = (0..<101).map { Route(id: UUID(), link: "trojan://fake@example.org:443", proof: "key\($0)") }
let trusted = Feed(id: UUID(), source: "https://sub.vokqem.ir/sub/test", routes: routes, grant: grant)
let device = String(repeating: "d",count:32)
var scores = [UUID:Metric]()
for (index, route) in routes.enumerated() {
    scores[route.id] = Metric(ms: index < 4 ? 55 : -1, jitter: 3, loss: 0, transfer: 50)
}
precondition(Quality.batches(trusted, metrics: scores, device: device).isEmpty)
for route in routes { scores[route.id] = Metric(ms: 80, jitter: 5, loss: 0, transfer: 120) }
let requests = Quality.batches(trusted, metrics: scores, device: device)
precondition(requests.count == 2 && !String(decoding: requests[0].httpBody!, as: UTF8.self).contains("fake"))
let other = Feed(id: UUID(), source:"https://sub.vokqem.ir.example/sub/x",routes:routes,grant:grant)
precondition(Quality.batches(other, metrics:scores, device: device).isEmpty)
scores.removeValue(forKey:routes[0].id)
precondition(Quality.batches(trusted, metrics:scores, device:device).isEmpty)
precondition(Traffic("upload=30; download=50; total=100")?.used == 80)
print("PASS: signed routes, poor/partial/foreign rejection, batches and traffic")
let old = try JSONDecoder().decode(Metric.self, from: Data(#"{"ms":64,"jitter":7,"loss":0,"transfer":84}"#.utf8))
precondition(old.first == nil && old.worst == nil && old.usable)
let failed = Metric.probe("invalid://")
precondition(failed.first == -1 && failed.worst == -1 && !failed.usable)
print("PASS: existing metrics and expanded native measurement buffer")
let placeholder = Route(id: UUID(), link: "vless://test@notice.invalid:443#Expired")
let normal = Route(id: UUID(), link: "vless://test@example.org:443#Valid", metric: old)
var legacy = Feed(id: UUID(), source: "https://example.org/sub", routes: [placeholder, normal])
precondition(legacy.separateNotices())
precondition(legacy.routes.count == 1 && legacy.routes.first?.id == normal.id && legacy.routes.first?.metric?.ms == 64)
precondition(!legacy.separateNotices() && legacy.notices == ["Expired"])
print("PASS: notice exclusion preserves real routes and metrics")
let testRoute = Route(id: UUID(), link: "vless://test@example.org:443?security=reality&type=tcp#🇮🇷🇫🇮")
precondition(testRoute.flag(for: nil) == "🇫🇮")
precondition(testRoute.flag(for: Metric(ms: 63,jitter: 4,loss: 0,transfer: 25,exitCode: "DE",iranTunnel: true)) == "🇩🇪")
precondition(testRoute.protocolLine == "VLESS · TCP · REALITY")
precondition(Traffic.format(1073741824) == "1 GiB")
print("PASS: traffic units, metadata and exit flag priority")

let slow = Metric(ms: 500, jitter: 10, loss: 0, transfer: 100)
let fast = Metric(ms: 50, jitter: 2, loss: 0, transfer: 100)
let formerFast = Route(id: UUID(), link: "vless://a", metric: fast)
let formerSlow = Route(id: UUID(), link: "vless://b", metric: slow)
let pinnedRoute = Route(id: UUID(), link: "vless://c", pinned: true, metric: slow)
let candidates = [formerFast, formerSlow, pinnedRoute]
let liveResults = [formerSlow.id: fast, formerFast.id: slow]
precondition(Route.ordered(candidates, live: [:], sortByQuality: true).map(\.id) == [pinnedRoute.id, formerFast.id, formerSlow.id])
precondition(Route.ordered(candidates, live: liveResults, sortByQuality: true).map(\.id) == [pinnedRoute.id, formerSlow.id, formerFast.id])
precondition(Route.ordered(candidates, live: liveResults, sortByQuality: false).map(\.id) == [pinnedRoute.id, formerFast.id, formerSlow.id])
print("PASS: live results reorder routes while preserving pinned priority and manual sorting")

let signedOnly = Feed(id: UUID(), source: trusted.source, routes: [routes[0]], grant: grant)
var mixedResults = Dictionary(uniqueKeysWithValues: routes.map { ($0.id, failed) })
mixedResults[routes[0].id] = fast
let foreignFeed = Feed(id: UUID(), source: "https://example.org/sub", routes: Array(routes.dropFirst()), grant: grant)
precondition(Quality.reports(for: [signedOnly, foreignFeed], selected: Set(mixedResults.keys), metrics: mixedResults, device: device).count == 1)
precondition(Quality.reports(for: [trusted], selected: Set(mixedResults.keys), metrics: mixedResults, device: device).isEmpty)
precondition(Quality.reports(for: [trusted], selected: Set(mixedResults.keys), metrics: [routes[0].id:fast], device: device).isEmpty)
let partialRun = Quality.reports(for: [trusted], selected: [routes[0].id], metrics: [routes[0].id:fast], device: device)
precondition(partialRun.count == 1)
let partialBody = try JSONSerialization.jsonObject(with: partialRun[0][0].httpBody!) as! [String:Any]
precondition(partialBody["selected"] as? Int == 1 && partialBody["measured"] as? Int == 1)
let weakFeed = Feed(id: UUID(), source: trusted.source, routes: Array(routes.dropFirst().prefix(5)), grant: grant)
precondition(Quality.reports(for: [signedOnly, weakFeed], selected: Set(mixedResults.keys), metrics: mixedResults, device: device).isEmpty)
mixedResults[routes[1].id] = fast
precondition(Quality.reports(for: [signedOnly, weakFeed], selected: Set(mixedResults.keys), metrics: mixedResults, device: device).count == 2)
print("PASS: mixed subscriptions, signed-only threshold, per-feed and partial filtering")

let providerNetwork = UUID()
let providerReport = ProviderReport(requests[0], network: providerNetwork)!
let decodedReport = try JSONDecoder().decode(ProviderReport.self, from: JSONEncoder().encode(providerReport))
precondition(decodedReport.network == providerNetwork)
precondition(decodedReport.request?.httpBody == requests[0].httpBody)
precondition(decodedReport.request?.url == requests[0].url)
precondition(decodedReport.request?.value(forHTTPHeaderField: "Authorization") == requests[0].value(forHTTPHeaderField: "Authorization"))
var invalidRequest = requests[0]
invalidRequest.url = URL(string: "http://panel.example/api/v1/sub-quality")
precondition(ProviderReport(invalidRequest, network: providerNetwork) == nil)
print("PASS: provider report preserves signed request, rejects insecure endpoint")

let xrayProfile = #"""
{"remarks":"🇩🇪 Germany4 🇮🇷","inbounds":[{"protocol":"socks","port":10808}],"outbounds":[{"protocol":"vless","settings":{"vnext":[{"address":"node.example.org","port":2083,"users":[{"id":"00000000-0000-4000-8000-000000000001","encryption":"none"}]}]},"streamSettings":{"security":"tls","network":"xhttp","tlsSettings":{"serverName":"tls.example.org","fingerprint":"firefox"},"xhttpSettings":{"mode":"stream-up","path":"/a?b=1&c=2","host":"front.example.org","extra":{"xPaddingBytes":"100-1000","xPaddingObfsMode":true}}}},{"protocol":"freedom"},{"protocol":"blackhole"}]}
"""#
for raw in [xrayProfile, Data(xrayProfile.utf8).base64EncodedString(), "[\(xrayProfile),\(xrayProfile)]"] {
    let imported = Feed.parse(raw) { line in line.withCString { VPValid($0) == 1 } }
    precondition(imported.count == 1 && imported[0].label == "🇩🇪 Germany4 🇮🇷")
    let parts = URLComponents(string: imported[0].link)!
    let fields = Dictionary(uniqueKeysWithValues: parts.queryItems!.map { ($0.name,$0.value ?? "") })
    precondition(parts.port == 2083 && fields["fp"] == "firefox" && fields["mode"] == "stream-up")
    precondition(fields["path"] == "/a?b=1&c=2" && fields["sni"] == "tls.example.org" && fields["host"] == "front.example.org")
    let padding = try! JSONSerialization.jsonObject(with: Data(fields["extra"]!.utf8)) as! [String:Any]
    precondition(padding["xPaddingObfsMode"] as? Bool == true && padding["xPaddingBytes"] as? String == "100-1000")
}
precondition(Feed.parse(xrayProfile.replacingOccurrences(of: "tls", with: "none")) { _ in true }.isEmpty)
precondition(Subscription.source(" https://sub.vokqem.ir/sub/test/info/?x=1#test ")?.absoluteString == "https://sub.vokqem.ir/sub/test?x=1")
print("PASS: Xray JSON, Base64, duplicate removal, padding and /info")
