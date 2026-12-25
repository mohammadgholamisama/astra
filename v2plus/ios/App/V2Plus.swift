import SwiftUI
import PhotosUI
import NetworkExtension
import OSLog

@main
struct V2Plus: App {
    @AppStorage("language") var language = 0
    @AppStorage("theme") var theme = 0
    init() {
        if #available(iOS 26.0, *) { ContinuedProbe.shared.register() }
    }
    var body: some Scene {
        WindowGroup {
            Home().preferredColorScheme(theme == 0 ? nil : theme == 1 ? .light : .dark)
                .appLanguage(language)
        }
    }
}

@MainActor
final class Model: ObservableObject {
    private func t(_ key: String) -> String { Words.get(key, UserDefaults.standard.integer(forKey: "language")) }
    @Published var feeds = [Feed]()
    @Published var message = ""
    @Published var busy = false

    @Published var status: NEVPNStatus = .disconnected
    var manager: NETunnelProviderManager?
    static var tunnelID: String? {
        guard let plugins = Bundle.main.builtInPlugInsURL,
              let urls = try? FileManager.default.contentsOfDirectory(at: plugins, includingPropertiesForKeys: nil) else { return nil }
        for url in urls where url.pathExtension == "appex" {
            guard let bundle = Bundle(url: url),
                  let info = bundle.infoDictionary?["NSExtension"] as? [String: Any],
                  info["NSExtensionPointIdentifier"] as? String == "com.apple.networkextension.packet-tunnel" else { continue }
            return bundle.bundleIdentifier
        }
        return nil
    }
    static var simulator: Bool {
        #if targetEnvironment(simulator)
        true
        #else
        false
        #endif
    }
    static var usesLocalProxy: Bool {
        simulator || UserDefaults.standard.bool(forKey: "proxyOnly")
    }
    @Published private(set) var proxyRunning = false
    var connected: Bool { proxyRunning || vpnActive }
    var vpnActive: Bool { [.connecting, .connected, .reasserting, .disconnecting].contains(status) }

    func load() async {
        do {
            let url = try Store.file("feeds")
            if FileManager.default.fileExists(atPath: url.path) {
                var stored = try JSONDecoder().decode([Feed].self, from: Data(contentsOf: url))
                var migrated = false
                for index in stored.indices {
                    if stored[index].separateNotices() { migrated = true }
                }
                feeds = stored
                if migrated { try save(stored) }
            }
            #if !targetEnvironment(simulator)
            manager = try await NETunnelProviderManager.loadAllFromPreferences().first {
                ($0.protocolConfiguration as? NETunnelProviderProtocol)?.providerBundleIdentifier == Self.tunnelID
            }
            updateStatus()
            if connected, let link = try? String(contentsOf: Store.file("active"), encoding: .utf8) {
                active = feeds.flatMap(\.routes).first { $0.link == link }?.id
            }
            #endif
        } catch { message = t("خواندن اطلاعات یا تنظیمات VPN ناموفق بود") }
    }
    func updateStatus() {
        let next = manager?.connection.status ?? .disconnected
        if status != next && total > 0 { stopTest() }
        if proxyRunning && [.connected, .connecting, .reasserting].contains(next) {
            VPStop()
            proxyRunning = false
            active = nil
        }
        status = next
    }
    func save(_ next: [Feed]) throws {
        try Store.save(JSONEncoder().encode(next), "feeds")
        feeds = next
    }
    let watch = NetworkWatch()
    @Published var measuring = Set<UUID>()
    @Published var partial = [UUID: Metric]()
    @Published var progress = 0
    @Published var total = 0
    @Published var active: UUID?
    @Published var liveDelay: Int?
    private var failures = 0
    private var recovering = false
    private var generation = 0
    func disconnect() {
        stopTest()
        generation += 1
        recovering = false
        failures = 0
        liveDelay = nil
        if proxyRunning {
            VPStop()
            proxyRunning = false
            active = nil
            message = ""
            return
        }
        manager?.connection.stopVPNTunnel()
    }
    func checkConnection() async {
        guard !busy, !recovering, status == .connected,
              let session = manager?.connection as? NETunnelProviderSession else { return }
        let ticket = generation
        let result: Int = await withCheckedContinuation { callback in
            do {
                try session.sendProviderMessage(Data("ping".utf8)) { response in
                    let text = response.map { String(decoding: $0, as: UTF8.self) }
                    callback.resume(returning: text.flatMap(Int.init) ?? -1)
                }
            } catch { callback.resume(returning: -1) }
        }
        guard ticket == generation, status == .connected else { return }
        liveDelay = result
        failures = result > 0 ? 0 : failures + 1
        guard failures >= 3, UserDefaults.standard.bool(forKey: "recover"),
              let feed = feeds.first(where: { item in item.routes.contains { $0.id == active } }) else { return }
        let choices = feed.routes.filter { $0.id != active }.sorted { ($0.metric?.score ?? .max) < ($1.metric?.score ?? .max) }
        guard !choices.isEmpty else { return }
        recovering = true
        defer { recovering = false }
        session.stopVPNTunnel()
        for _ in 0..<40 {
            guard generation == ticket, !Task.isCancelled else { return }
            if session.status == .disconnected {
                updateStatus()
                begin(Array(choices.prefix(6)), automatic: true)
                return
            }
            try? await Task.sleep(nanoseconds: 200_000_000)
        }
    }
    @Published var testJob: Task<Void, Never>?
    private var reports: Bool { UserDefaults.standard.bool(forKey: "reports") }
    private let qualityLog = Logger(subsystem: "com.example.v2plus", category: "Quality")

    func mutate(_ id: UUID, _ action: (inout Feed) -> Void) {
        guard !busy, let index = feeds.firstIndex(where: { $0.id == id }) else { return }
        var copy = feeds
        action(&copy[index])
        if copy[index].routes.isEmpty { copy.remove(at: index) }
        do { try save(copy) } catch { message = t("ذخیره ناموفق بود") }
    }
    @discardableResult
    func add(_ input: String, quiet: Bool = false) async -> Bool {
        guard !busy else { return false }
        busy = true
        defer { busy = false }
        do {
            var text = input.trimmingCharacters(in: .whitespacesAndNewlines)
            var next = feeds
            if let url = Subscription.source(text) {
                text = url.absoluteString
                var item = try await Subscription.fetch(url, quality: reports)
                if let i = next.firstIndex(where: { $0.source.flatMap(Subscription.source) == url }) {
                    let old = Dictionary(next[i].routes.map { ($0.link, $0) }, uniquingKeysWith: { first,_ in first })
                    item.routes = item.routes.map { fresh in
                        guard var saved = old[fresh.link] else { return fresh }
                        saved.proof = fresh.proof
                        return saved
                    }
                    next[i].source = text
                    next[i].routes = item.routes
                    next[i].notices = item.notices
                    next[i].grant = item.grant
                    next[i].traffic = item.traffic ?? next[i].traffic
                    next[i].refreshed = item.refreshed
                    next[i].title = item.title
                } else { next.append(item) }
            } else {
                let routes = Feed.parse(text) { line in line.withCString { VPValid($0) == 1 } }
                guard !routes.isEmpty else { message = t("کانفیگ قابل استفاده پیدا نشد"); return false }
                let previous = Set(next.filter { $0.source == nil }.flatMap { $0.routes.map(\.link) })
                let unique = routes.filter { !previous.contains($0.link) }
                if unique.isEmpty { message = t("این کانفیگ قبلاً ذخیره شده"); return false }
                if let i = next.firstIndex(where: { $0.source == nil }) { next[i].routes += unique }
                else { next.append(Feed(id: UUID(), source: nil, routes: unique)) }
            }
            try save(next)
            if !quiet {
                message = t("ذخیره شد")
                if UserDefaults.standard.bool(forKey: "autoPing") {
                    let target = next.first { $0.source == text } ?? next.first { $0.source == nil && !text.lowercased().hasPrefix("https://") }
                    if let target {
                        busy = false
                        begin(target.routes)
                    }
                }
            }
            return true
        } catch { if !quiet { message = t("دریافت یا ذخیرهٔ اشتراک ناموفق بود") }; return false }
    }
    private var backgroundID: UIBackgroundTaskIdentifier = .invalid
    private func finishBackground() {
        guard backgroundID != .invalid else { return }
        let id = backgroundID
        backgroundID = .invalid
        UIApplication.shared.endBackgroundTask(id)
    }
    func checkpoint() {
        guard !partial.isEmpty else { return }
        var copy = feeds
        for i in copy.indices {
            for j in copy[i].routes.indices {
                if let result = partial[copy[i].routes[j].id] { copy[i].routes[j].metric = result }
            }
        }
        feeds = copy
        do { try Store.save(JSONEncoder().encode(copy), "feeds") }
        catch { message = t("ذخیرهٔ نتایج ناموفق بود") }
    }
    private func providerMessage(_ data: Data, timeout: Double = 25) async -> Data? {
        guard !Task.isCancelled,
              let session = manager?.connection as? NETunnelProviderSession, session.status == .connected else { return nil }
        return await withCheckedContinuation { callback in
            let reply = ProbeReply(callback)
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout) { reply.finish(nil) }
            do { try session.sendProviderMessage(data) { reply.finish($0) } }
            catch { reply.finish(nil) }
        }
    }

    private let probes = ProbeQueue.make(limit: ProbeQueue.appLimit)

    private func measure(_ link: String, providerNetwork: UUID?, timeout: Int, pingOnly: Bool) async -> Metric? {
        guard !Task.isCancelled else { return nil }
        guard let providerNetwork else {
            guard !vpnActive else { return nil }
            return await withCheckedContinuation { reply in
                probes.addOperation {
                    reply.resume(returning: Metric.probe(link, timeoutMS: timeout, pingOnly: pingOnly))
                }
            }
        }
        guard let data = try? JSONEncoder().encode(RouteProbe(link: link, timeoutMS: timeout, pingOnly: pingOnly, network: providerNetwork)),
              let response = await providerMessage(data) else { return nil }
        return try? JSONDecoder().decode(Metric.self, from: response)
    }

    private func uploadThroughProvider(_ request: URLRequest, network: UUID) async -> Int? {
        guard reports, let report = ProviderReport(request, network: network),
              let data = try? JSONEncoder().encode(report),
              let response = await providerMessage(data, timeout: 15) else { return nil }
        return try? JSONDecoder().decode(Int.self, from: response)
    }

    private func refreshReportCredentials(for routes: [Route]) async {
        let selected = Set(routes.map(\.id))
        var next = feeds
        var changed = false
        for index in next.indices {
            guard reports, !Task.isCancelled else { return }
            let feed = next[index]
            let targeted = feed.routes.filter { selected.contains($0.id) }
            guard !targeted.isEmpty, let source = feed.source, let url = URL(string: source),
                  Grant.trusted(url), feed.grant?.valid != true || targeted.allSatisfy({ $0.proof == nil }) else { continue }
            guard let fresh = try? await Subscription.fetch(url, quality: true),
                  let grant = fresh.grant, grant.valid else {
                qualityLog.notice("Quality credentials unavailable for a selected subscription")
                continue
            }
            let proofs = Dictionary(fresh.routes.compactMap { route in
                route.proof.map { (route.link, $0) }
            }, uniquingKeysWith: { first, _ in first })
            next[index].grant = grant
            for routeIndex in next[index].routes.indices {
                next[index].routes[routeIndex].proof = proofs[next[index].routes[routeIndex].link]
            }
            changed = true
        }
        guard changed, reports, !Task.isCancelled else { return }
        do { try save(next) }
        catch { qualityLog.notice("Could not save refreshed quality credentials") }
    }

    func begin(_ routes: [Route], automatic: Bool = false, userBatch: Bool = false, resuming: Bool = false) {
        guard testJob == nil, !routes.isEmpty, !busy, !connected || (!automatic && (proxyRunning || status == .connected)) else { return }
        let selected = Set(routes.map(\.id))
        pausedRoutes.removeAll()
        var cleared = feeds
        for i in cleared.indices {
            for j in cleared[i].routes.indices where !resuming && selected.contains(cleared[i].routes[j].id) {
                cleared[i].routes[j].metric = nil
            }
        }
        do { try save(cleared) }
        catch { message = t("ذخیرهٔ نتایج ناموفق بود"); return }
        if let active, selected.contains(active) { liveDelay = nil }
        let id = UUID()
        runID = id
        busy = true
        total = routes.count
        progress = 0
        message = ""
        testJob = Task {
            guard runID == id else { return }
            await test(routes, automatic: automatic, userBatch: userBatch, id: id, resuming: resuming)
            if runID == id { finishTest(success: progress == total) }
        }
    }

    private var runID: UUID?
    private var pausedRoutes = Set<UUID>()

    private func expireBatch(_ routes: [Route], id: UUID) {
        guard runID == id else { return }
        if UIApplication.shared.applicationState != .active {
            pausedRoutes = Set(routes.compactMap { route in
                guard let metric = partial[route.id], !metric.initialOnly else { return route.id }
                return nil
            })
        }
        stopTest()
    }

    func resumeBatch() {
        guard !pausedRoutes.isEmpty else { return }
        let remaining = feeds.flatMap(\.routes).filter { pausedRoutes.contains($0.id) }
        begin(remaining, userBatch: true, resuming: true)
    }

    func stopTest() {
        guard runID != nil else { return }
        testJob?.cancel()
        VPCancelProbes()
        if let session = manager?.connection as? NETunnelProviderSession, session.status == .connected {
            try? session.sendProviderMessage(Data("stop-probes".utf8))
        }
        finishTest(success: false)
    }

    private func finishTest(success: Bool) {
        runID = nil
        if !success { checkpoint() }
        if #available(iOS 26.0, *) { ContinuedProbe.shared.finish(success: success) }
        finishBackground()
        measuring.removeAll()
        partial.removeAll()
        total = 0
        busy = false
        testJob = nil
    }

    private func test(_ routes: [Route], automatic: Bool, userBatch: Bool, id: UUID, resuming: Bool) async {
        if #available(iOS 26.0, *), userBatch && routes.count > 1 {
            ContinuedProbe.shared.start(title: t("testPingAction"), count: routes.count) { [weak self] in
                guard let self, self.runID == id else { return }
                self.expireBatch(routes, id: id)
            }
        }
        backgroundID = UIApplication.shared.beginBackgroundTask(withName: "v2Plus quality") { [weak self] in
            guard let self, self.runID == id else { return }
            if #available(iOS 26.0, *), ContinuedProbe.shared.active {
                self.finishBackground()
                return
            }
            self.expireBatch(userBatch ? routes : [], id: id)
        }
        let reportRequested = reports && !automatic && !resuming

        guard !Task.isCancelled else { return }
        let epoch = watch.revision
        let viaProvider = status == .connected
        var providerNetwork: UUID?
        if viaProvider {
            guard let response = await providerMessage(Data("quality-network".utf8)),
                  let token = try? JSONDecoder().decode(UUID.self, from: response) else {
                guard runID == id else { return }
                message = t("تست لغو شد یا شبکه تغییر کرد")
                return
            }
            providerNetwork = token
        }
        guard runID == id else { return }
        let network = providerNetwork
        let timeout = Metric.configuredTimeoutMS
        var results = [UUID: Metric]()
        let split = routes.count > 1
        for pingOnly in split ? [true, false] : [false] {
            guard runID == id, !Task.isCancelled, epoch == watch.revision else { return }
            let candidates = pingOnly || !split ? routes : routes.filter { results[$0.id]?.initialOnly == true }
            if candidates.isEmpty { break }
            if split && !pingOnly {
                total = routes.count + candidates.count
                if #available(iOS 26.0, *), userBatch { ContinuedProbe.shared.resize(total) }
            }
            var iterator = candidates.makeIterator()
            let complete = await withTaskGroup(of: (UUID, Metric?).self) { group in
                let limit = viaProvider ? ProbeQueue.tunnelLimit : ProbeQueue.appLimit
                @MainActor func enqueue(_ route: Route) {
                    measuring.insert(route.id)
                    group.addTask {
                        let value = await self.measure(route.link, providerNetwork: network, timeout: timeout, pingOnly: pingOnly)
                        return (route.id, value)
                    }
                }
                for _ in 0..<min(candidates.count, limit) {
                    if let route = iterator.next() { enqueue(route) }
                }
                for await (key, value) in group {
                    guard runID == id, !Task.isCancelled, epoch == watch.revision, let value else {
                        group.cancelAll()
                        return false
                    }
                    results[key] = value
                    if value.ms > 0 || partial[key] == nil { partial[key] = value }
                    measuring.remove(key)
                    progress += 1
                    if progress.isMultiple(of: 10) || UIApplication.shared.applicationState != .active { checkpoint() }
                    if #available(iOS 26.0, *), userBatch { ContinuedProbe.shared.update(progress) }
                    if let route = iterator.next() { enqueue(route) }
                }
                return true
            }
            guard complete else { return }
        }
        guard runID == id else { return }
        guard !Task.isCancelled, epoch == watch.revision, results.count == routes.count else {
            message = t("تست لغو شد یا شبکه تغییر کرد")
            return
        }
        var next = feeds
        for i in next.indices {
            for j in next[i].routes.indices {
                if let value = partial[next[i].routes[j].id] { next[i].routes[j].metric = value }
            }
        }
        do { try save(next) } catch { checkpoint(); return }

        if viaProvider || proxyRunning, let active, let value = results[active] { liveDelay = value.ms }
        let good = results.values.filter(\.usable).count
        message = t("مسیرهای سالم") + " · " + "\u{2066}\(good)/\(routes.count)\u{2069}"
        if reportRequested && reports && (viaProvider ? status == .connected : !vpnActive) {
            await refreshReportCredentials(for: routes)
            guard runID == id, !Task.isCancelled, epoch == watch.revision else { return }
            let device = UserDefaults.standard.string(forKey: "reportDevice") ?? UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: "")
            UserDefaults.standard.set(device, forKey: "reportDevice")
            let groups = Quality.reports(for: feeds, selected: Set(routes.map(\.id)), metrics: results, device: device)
            qualityLog.notice("Quality run: \(routes.count) tested; \(groups.count) eligible subscription groups")
            for requests in groups {
                guard reports, (viaProvider ? status == .connected : !vpnActive),
                      !Task.isCancelled, watch.revision == epoch else { break }
                let accepted: Bool
                if let network {
                    accepted = await Subscription.send(requests, watch: watch, revision: epoch) { request in
                        await self.uploadThroughProvider(request, network: network)
                    }
                } else {
                    accepted = await Subscription.send(requests, watch: watch, revision: epoch)
                }
                qualityLog.notice("Quality upload accepted: \(accepted, privacy: .public)")
            }
        }
        guard runID == id else { return }
        if automatic && good == 0 { message = t("سرور سالمی برای اتصال پیدا نشد") }
        if automatic, !Task.isCancelled, let best = routes.filter({ results[$0.id]?.usable == true })
            .min(by: { (results[$0.id]?.score ?? Int.max) < (results[$1.id]?.score ?? Int.max) }) {
            finishTest(success: true)
            await connect(best)
        }
    }
    func connect(_ route: Route) async {
        stopTest()
        guard !busy && !connected else { return }
        busy = true
        defer { busy = false }
        if Self.usesLocalProxy {
            let link = route.link
            let started = await Task.detached(priority: .userInitiated) {
                link.withCString { VPStartProxy($0) == 0 }
            }.value
            guard started else { message = t("proxyError"); return }
            guard !vpnActive, !Task.isCancelled else { VPStop(); return }
            proxyRunning = true
            active = route.id
            liveDelay = nil
            message = "127.0.0.1:10808"
            return
        }
        #if targetEnvironment(simulator)
        message = t("برای اتصال VPN از آیفون واقعی استفاده کنید")
        return
        #else
        do {
            let m = manager ?? NETunnelProviderManager()
            let proto = NETunnelProviderProtocol()
            guard let tunnelID = Self.tunnelID else {
                message = t("راه‌اندازی VPN ناموفق بود") + " · Tunnel.appex / Network Extension"
                return
            }
            proto.providerBundleIdentifier = tunnelID
            proto.serverAddress = "v2Plus"
            m.protocolConfiguration = proto
            m.localizedDescription = "v2Plus"
            m.isEnabled = true
            try await m.saveToPreferences()
            try await m.loadFromPreferences()
            try? Store.save(Data(route.link.utf8), "active")
            generation += 1
            failures = 0
            liveDelay = nil
            active = route.id
            manager = m
            guard let session = m.connection as? NETunnelProviderSession else { throw URLError(.cannotConnectToHost) }
            try session.startTunnel(options: ["route": route.link as NSString])
            updateStatus()
            message = route.label
        } catch {
            active = nil
            updateStatus()
            let detail = error as NSError
            message = t("راه‌اندازی VPN ناموفق بود") + " · " + detail.domain + " (\(detail.code))"
        }
        #endif
    }
}

struct Home: View {
    @StateObject private var model = Model()
    @State private var examples = false
    var demonstration = false
    @State private var input = ""
    @State private var manual = false
    @State private var replaceRoute: Route?
    @State private var pendingCleanup = false
    @State private var query = ""
    @State private var adding = false
    @State private var scanning = false
    @State private var settings = false
    @State private var qr: QRItem?
    @AppStorage("selectedFeed") private var savedFeed = ""
    @State private var selected: UUID?
    @State private var confirmFeed = false
    @State private var deletion: Feed?
    @State private var editing: Route?
    @State private var alias = ""
    @AppStorage("privacyV2") private var accepted = false
    @AppStorage("reports") private var reports = !UserDefaults.standard.bool(forKey: "privacyV2")
    @AppStorage("proxyOnly") private var proxyOnly = false
    @AppStorage("sort") private var sort = true
    @AppStorage("theme") private var theme = 0
    @Environment(\.accessibilityReduceMotion) var reduceMotion
    @Environment(\.scenePhase) private var phase

    private var visible: [Feed] {
        model.feeds.filter { selected == nil || selected == $0.id }
    }
    private func rows(_ list: [Route]) -> [Route] {
        let filtered = list.filter { query.isEmpty || $0.label.localizedCaseInsensitiveContains(query) ||
            $0.scheme.localizedCaseInsensitiveContains(query) }
        return Route.ordered(filtered, live: model.partial, sortByQuality: sort)
    }
    private var pingLocked: Bool { demonstration || model.busy || model.testJob != nil || (model.vpnActive && model.status != .connected) }
    private var locked: Bool { demonstration || model.connected || model.busy || model.testJob != nil }

    var body: some View {
        Group {
            if demonstration {
                VStack(spacing: 0) {
                    Button { dismiss() } label: {
                        Label(t("پیش‌نمایش · داده‌های نمونه · بستن"), systemImage: "xmark.circle")
                            .font(.custom("Vazirmatn-Regular", size: 15, relativeTo: .subheadline).bold()).padding(8)
                    }
                    dashboard
                }.background(p.canvas.ignoresSafeArea())
            } else if accepted { dashboard }
            else {
                ScrollView {
                    VStack(alignment: .leading, spacing: 20) {
                        Text("v2Plus").font(.largeTitle.bold())
                        Label(t("حریم خصوصی"), systemImage: "lock.shield.fill").font(.title2.bold()).foregroundColor(p.mint)
                        VStack(alignment: .leading, spacing: 18) {
                        Text(t("لینک و کلیدها روی دستگاه ذخیره می‌شوند. دریافت ساب با سرور ارائه‌دهنده انجام می‌شود. ترافیک VPN از سرور انتخابی عبور می‌کند. تست کیفیت با Google و Cloudflare ارتباط برقرار می‌کند."))
                        Text(t("با فعال‌سازی گزارش، برای ساب معتبر آسترا شناسهٔ تصادفی نصب، شناسهٔ امضاشدهٔ مسیر، پینگ، نوسان و افت ارسال می‌شود. سرور آسترا شبکه را از IP درخواست تشخیص می‌دهد."))
                        Text(t("qualityPhysicalNetwork"))
                        Toggle(t("ارسال گزارش به آسترا"), isOn: $reports)
                        privacyPolicyLink

                        }.padding(20).tile(p.surface, 22)
                        Button {
                            UserDefaults.standard.set(reports, forKey: "reports")
                            accepted = true
                        } label: {
                            Text(t("ادامه")).bold().frame(maxWidth: .infinity, minHeight: 52)
                                .foregroundColor(p.dark ? .black : .white).tile(p.mint, 16)
                        }
                    }.padding(22)
                }.background(p.canvas.ignoresSafeArea())
            }
        }
            .fullScreenCover(isPresented: $examples) { Home(demonstration: true).appLanguage(language) }
            .task {
                #if DEBUG && targetEnvironment(simulator)
                if !demonstration && ProcessInfo.processInfo.arguments.contains("--preview-cards") {
                    examples = true
                    return
                }
                #endif
                if demonstration { model.feeds = Feed.examples }
                else if accepted { await startup() }
            }
            .onChange(of: model.active) { id in if let id { picked = id.uuidString } }
            .onChange(of: language) { _ in model.message = "" }
            .onChange(of: accepted) { yes in if yes { Task { await startup() } } }
            .onReceive(NotificationCenter.default.publisher(for: .NEVPNStatusDidChange)) { _ in model.updateStatus() }
            .onChange(of: phase) { next in
                if next != .active { model.checkpoint() }
                else { model.updateStatus(); model.resumeBatch() }
            }
            .task(id: phase) {
                while phase == .active && !Task.isCancelled {
                    do { try await Task.sleep(nanoseconds: 15_000_000_000) } catch { break }
                    await model.checkConnection()
                }
            }
            .onChange(of: selected) { if !demonstration { savedFeed = $0?.uuidString ?? "" } }
            .task(id: selected) {
                while !Task.isCancelled {
                    do { try await Task.sleep(nanoseconds: 60_000_000_000) } catch { break }
                    if phase == .active, !locked, let id = selected,
                       let url = model.feeds.first(where: { $0.id == id })?.source {
                        await model.add(url, quiet: true)
                    }
                }
            }
            .sheet(isPresented: $adding, onDismiss: { input = ""; replaceRoute = nil; manual = false; afterSheet() }) { importForm.appLanguage(language) }
            .confirmationDialog(t("حذف کانفیگ‌های بی‌پاسخ از فهرست فعلی؟"), isPresented: $pendingCleanup) {
                Button(t("حذف مسیرهای بی‌پاسخ"), role: .destructive) {
                    let ids = Set(rows(visible.flatMap(\.routes)).filter { $0.metric?.ms == -1 }.map(\.id))
                    for feed in visible {
                        model.mutate(feed.id) { $0.routes.removeAll { ids.contains($0.id) } }
                    }
                    selected = nil
                }
            }
            .sheet(isPresented: $scanning) {
                Scanner { value in
                    scanning = false
                    if value.isEmpty { model.message = t("دسترسی به دوربین لازم است") }
                    else { selected = nil; Task { await model.add(value) } }
                }
            }
            .sheet(item: $qr) { item in
                if let image = item.image {
                    Image(uiImage: image).interpolation(.none).resizable().scaledToFit().padding(32).background(Color.white)
                } else { Text(t("لینک برای کد QR طولانی است")) }
            }

            .onChange(of: photo) { item in if let item { Task { await readPhoto(item) } } }
            .sheet(item: $details) { quality($0).appLanguage(language) }
            .sheet(isPresented: $subscriptions, onDismiss: afterSheet) { chooser.appLanguage(language) }
            .fullScreenCover(isPresented: $settings, onDismiss: afterSheet) { preferences.appLanguage(language) }
            .alert(t("حذف اشتراک و کانفیگ‌ها؟"), isPresented: $confirmFeed, presenting: deletion) { feed in
                Button(t("حذف"), role: .destructive) {
                    selected = nil
                    model.mutate(feed.id) { $0.routes.removeAll() }
                    try? FileManager.default.removeItem(at: Store.file("active"))
                }
                Button(t("لغو"), role: .cancel) {}
            }
            .alert(t("نام کانفیگ"), isPresented: Binding(get: { editing != nil }, set: { if !$0 { editing = nil } }), presenting: editing) { route in
                TextField(t("نام"), text: $alias)
                Button(t("ذخیره")) {
                    if let feed = visible.first(where: { $0.routes.contains(where: { $0.id == route.id }) }) {
                        model.mutate(feed.id) { item in
                            if let i = item.routes.firstIndex(where: { $0.id == route.id }) { item.routes[i].alias = alias }
                        }
                    }
                }
                Button(t("لغو"), role: .cancel) {}
            }
            .tint(p.mint)
    }

    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) var scheme
    @AppStorage("language") var language = 0
    @AppStorage("timeoutMS") var timeout = Metric.defaultTimeoutMS
    @AppStorage("onLaunch") var onLaunch = false
    @AppStorage("pickedRoute") var picked = ""
    @State var subscriptions = false
    @State var searching = false
    @State var details: Route?
    @State var photo: PhotosPickerItem?
    @State var nextSheet = ""
    private var p: Palette { Palette(dark: scheme == .dark) }
    private func t(_ key: String) -> String { Words.get(key, language) }
    @State private var sampleSelection: UUID?
    private var current: Route? {
        if demonstration {
            return model.feeds.first?.routes.first(where: { $0.id == sampleSelection }) ?? model.feeds.first?.routes.first
        }
        let id = model.connected ? model.active : UUID(uuidString: picked)
        for feed in (model.connected ? model.feeds : visible) {
            if let route = feed.routes.first(where: { $0.id == id }) { return route }
        }
        return model.connected ? nil : visible.first?.routes.first
    }
    private var filteredCount: Int {
        query.isEmpty ? visible.reduce(0) { $0 + $1.routes.count } : targets.count
    }
    private var targets: [Route] { rows(visible.flatMap(\.routes)) }
    @State private var started = false
    private func startup() async {
        guard !started else { return }
        started = true
        await model.load()
        if let saved = UUID(uuidString: savedFeed), model.feeds.contains(where: { $0.id == saved }) { selected = saved }
        if onLaunch { model.begin(model.feeds.flatMap(\.routes), userBatch: true) }
    }
    private func paste() {
        guard let value = UIPasteboard.general.string, !value.isEmpty else {
            model.message = t("clipboardEmpty")
            return
        }
        selected = nil
        Task { await model.add(value) }
    }
    private func syncAll() {
        let urls = model.feeds.compactMap(\.source)
        Task {
            var failed = 0
            for url in urls {
                if !(await model.add(url, quiet: true)) { failed += 1 }
            }
            model.message = "\(t("syncAllAction")) · \(urls.count - failed)/\(urls.count)"
        }
    }
    private func icon(_ name: String, _ key: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: name).font(.system(size: 17, weight: .medium))
                .frame(width: 44, height: 44).background(p.raised, in: Circle()).contentShape(Rectangle())
        }.accessibilityLabel(t(key)).accessibilityIdentifier(key)
    }
    private var toolbar: some View {
        HStack(spacing: 6) {
            Text("v2Plus").font(.system(size: 27, weight: .bold)).minimumScaleFactor(0.7)
            Spacer(minLength: 0)
            if !model.feeds.isEmpty {
                icon(searching ? "xmark" : "magnifyingglass", "searchPlaceholder") {
                    searching.toggle()
                    query = ""
                }
                Button {
                    if model.testJob != nil { model.stopTest() } else { model.begin(targets, userBatch: true) }
                } label: {
                    DashboardActionLabel(title: t(model.testJob == nil ? "testPingAction" : "stopTesting"),
                                         systemImage: model.testJob == nil ? "speedometer" : "stop.fill")
                        .padding(.horizontal, 8).frame(minHeight: 44)
                        .foregroundColor(p.onTone).tile(p.tone)
                }.accessibilityIdentifier("pingAll").disabled(model.testJob == nil && (pingLocked || filteredCount == 0))
            }
            icon("plus", "addConfigFab") { adding = true }.disabled(locked)
            icon("gearshape", "tabSettings") { settings = true }.disabled(demonstration)
        }.lineLimit(1).minimumScaleFactor(0.7).padding(.top, 12)
    }
    @ViewBuilder private var privacyPolicyLink: some View {
        if let value = Bundle.main.object(forInfoDictionaryKey: "V2PlusPrivacyPolicyURL") as? String,
           let url = URL(string: value), url.scheme == "https", url.host != nil {
            Link(t("privacyPolicyLink"), destination: url)
        }
    }

    private var filters: some View {
        HStack(spacing: 6) {
            Button { if !demonstration { subscriptions = true } } label: {
                HStack(spacing: 5) {
                    Image(systemName: "folder.fill").foregroundColor(p.mint)
                    Text(selected == nil ? t("allConfigsFilter") : visible.first?.name ?? "—").font(.caption.weight(.medium)).truncationMode(.middle)
                    Spacer(minLength: 0)
                    Text("\(filteredCount)").font(.caption.monospacedDigit()).fixedSize().foregroundColor(p.muted)
                    Image(systemName: "chevron.down")
                }.padding(.horizontal, 9).frame(height: 44).tile(p.surface)
            }
            Button { model.begin(targets, automatic: true) } label: {
                DashboardActionLabel(title: t("autoConnectAction"), systemImage: "bolt.fill")
                    .padding(.horizontal, 8).frame(minHeight: 44)
                    .foregroundColor(p.onTone).tile(p.tone)
            }.disabled(locked || filteredCount == 0)
            Button { syncAll() } label: {
                DashboardActionLabel(title: t("syncAllAction"), systemImage: "arrow.triangle.2.circlepath")
                    .padding(.horizontal, 8).frame(minHeight: 44)
                    .foregroundColor(p.blue).tile(p.blue.opacity(0.12))
            }.disabled(locked || !model.feeds.contains { $0.source != nil })
        }.font(.caption.weight(.medium)).lineLimit(1).minimumScaleFactor(0.86)
    }
    private var empty: some View {
        VStack(spacing: 14) {
            Text(t("emptyConfigsTitle")).font(.custom("Vazirmatn-Regular", size: 19, relativeTo: .title3).bold()).padding(.bottom, 6)
            Button(action: paste) {
                Label(t("smartPasteClipboard"), systemImage: "doc.on.clipboard")
                    .frame(maxWidth: .infinity, minHeight: 52).foregroundColor(p.dark ? .black : .white).tile(p.mint, 16)
            }
            Button { scanning = true } label: {
                Label(t("scanQrCode"), systemImage: "qrcode.viewfinder")
                    .frame(maxWidth: .infinity, minHeight: 52).foregroundColor(p.onTone).tile(p.tone, 16)
            }
            gallery
            sampleButton
        }.disabled(locked).font(.custom("Vazirmatn-Regular", size: 17, relativeTo: .headline)).padding(24).frame(maxHeight: .infinity)
    }
    private var sampleButton: some View {
        Button {
            if adding { nextSheet = "examples"; adding = false }
            else { examples = true }
        } label: {
            Label(t("loadPreviewSamples"), systemImage: "flask").font(.custom("Vazirmatn-Regular", size: 15, relativeTo: .subheadline)).foregroundColor(p.mint)
        }
    }
    private var gallery: some View {
        PhotosPicker(selection: $photo, matching: .images) {
            Label(t("scanQrFromGallery"), systemImage: "photo").font(.custom("Vazirmatn-Regular", size: 15, relativeTo: .subheadline)).foregroundColor(p.mint)
        }
    }
    private func readPhoto(_ item: PhotosPickerItem) async {
        defer { photo = nil }
        guard let data = try? await item.loadTransferable(type: Data.self),
              let image = CIImage(data: data),
              let detector = CIDetector(ofType: CIDetectorTypeQRCode, context: nil),
              let qr = detector.features(in: image).first as? CIQRCodeFeature,
              let value = qr.messageString else { model.message = t("qrNotFoundInImage"); return }
        adding = false
        selected = nil
        await model.add(value)
    }
    private var cards: some View {
        let chosen = current?.id
        let feeds = visible
        let index = Dictionary(uniqueKeysWithValues: feeds.flatMap { feed in feed.routes.map { ($0.id, feed.id) } })
        let byID = Dictionary(uniqueKeysWithValues: feeds.map { ($0.id, $0) })
        var ordered = rows(feeds.flatMap(\.routes))
        if let index = ordered.firstIndex(where: { $0.id == chosen }), index != 0 {
            let item = ordered.remove(at: index)
            ordered.insert(item, at: 0)
        }
        return LazyVStack(spacing: 8) {
            ForEach(ordered) { route in
                if let id = index[route.id], let feed = byID[id] {
                    routeRow(feed, route, chosen: chosen == route.id).id(route.id)
                }
            }
        }.animation(sort && !reduceMotion && model.testJob == nil ? .easeInOut(duration: 0.22) : nil, value: ordered.map(\.id))
    }
    private var dashboard: some View {
        VStack(spacing: 10) {
            toolbar
            if searching {
                TextField(t("searchPlaceholder"), text: $query).accessibilityIdentifier("routeSearch").padding(12).tile(p.surface, 16)
            }
            if model.busy {
                if model.total > 0 {
                    HStack {
                        ProgressView(value: Double(model.progress), total: Double(model.total))
                        Text("\(model.progress)/\(model.total)").accessibilityIdentifier("testProgress").font(.caption.monospacedDigit())
                    }
                } else { ProgressView(t("importingStatus")).font(.custom("Vazirmatn-Regular", size: 12, relativeTo: .caption)) }
            }
            if !model.message.isEmpty {
                Button { model.message = "" } label: {
                    HStack { Text(model.message); Spacer(); Image(systemName: "xmark") }
                        .font(.custom("Vazirmatn-Regular", size: 12, relativeTo: .caption)).padding(9).tile(p.raised)
                }
            }
            if model.feeds.isEmpty { empty }
            else {
                filters
                if selected != nil, let feed = visible.first, feed.source != nil {
                    traffic(feed)
                    if let notices = feed.notices, !notices.isEmpty {
                        Text(notices.joined(separator: " · ")).font(.caption).lineLimit(2)
                            .padding(7).frame(maxWidth: .infinity).tile(p.surface, 12)
                    }
                }
                ScrollViewReader { proxy in
                    ScrollView { cards }.scrollDismissesKeyboard(.immediately)
                        .onChange(of: current?.id) { id in
                            guard let id else { return }
                            withAnimation(reduceMotion ? nil : .easeInOut(duration: 0.26)) {
                                proxy.scrollTo(id, anchor: .top)
                            }
                        }
                }
                dock.disabled(demonstration)
            }
        }.padding(.horizontal, 16).foregroundColor(p.ink).background(p.canvas.ignoresSafeArea())
            .buttonStyle(.plain)
    }
    private func displayName(_ route: Route) -> String {
        let cleaned = route.label.filter { !($0.unicodeScalars.first.map { (127462...127487).contains($0.value) } ?? false) }
            .trimmingCharacters(in: .whitespaces)
        return cleaned.isEmpty ? route.scheme : cleaned
    }
    private func routeTitle(_ route: Route, lines: Int = 2) -> some View {
        let name = displayName(route)
        let prefix = name.prefix { $0 == "#" || $0.isNumber }
        let numbered = prefix.hasPrefix("#") && prefix.count > 1
        let title = numbered ? String(name.dropFirst(prefix.count).drop(while: { $0 == "." || $0.isWhitespace })) : name
        return HStack(alignment: .firstTextBaseline, spacing: 4) {
            if numbered {
                Text(String(prefix)).font(.caption.monospacedDigit().bold()).fixedSize()
                    .environment(\.layoutDirection, .leftToRight)
            }
            CardTitle(text: title, lines: lines)
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
    private func badge(_ route: Route?, selected: Bool = false) -> some View {
        let result = route.flatMap { model.partial[$0.id] ?? $0.metric }
        let tunnel = result?.iranTunnel == true
        let accent = tunnel ? Color.orange : p.blue
        return ZStack {
            if let flag = route?.flag(for: result) {
                Text(flag).font(.system(size: 24))
            } else { Image(systemName: "globe").font(.title2) }
        }.frame(width: 44, height: 44).tile(accent.opacity(0.10), 13, line: accent.opacity(tunnel ? 0.6 : 0.2))
            .overlay(alignment: .bottomLeading) {
                if tunnel {
                    Text("🇮🇷").font(.system(size: 12)).padding(.horizontal, 3)
                        .tile(p.surface, 6, line: p.line).padding(1)
                }
            }.overlay(alignment: .topTrailing) {
                if selected { Circle().fill(p.mint).frame(width: 8, height: 8) }
            }.environment(\.layoutDirection, .leftToRight)
    }
    private var dock: some View {
        let route = current
        let up = model.proxyRunning || model.status == .connected
        let delay = up ? model.liveDelay : route?.metric?.ms
        return HStack(spacing: 10) {
            badge(route, selected: true)
            VStack(alignment: .leading, spacing: 6) {
                if let route { routeTitle(route, lines: 1) } else { Text(t("noServerSelected")) }
                HStack(spacing: 6) {
                    Text(t(model.proxyRunning ? "proxyActive" : up ? "statusOn" : model.connected ? "statusConnecting" : "statusOff"))
                        .padding(5).tile(Color.white.opacity(0.13), 9)
                    Button {
                        if let route { model.begin([route]) }
                    } label: {
                        Label(delay.map { $0 > 0 ? "\($0) ms" : t("pingTimeout") } ?? t("tapToRefreshPing"),
                              systemImage: "arrow.clockwise").foregroundColor(.rgb(0x2EE6C5))
                    }.accessibilityIdentifier("testSelected").disabled(pingLocked)
                }.font(.custom("Vazirmatn-Regular", size: 12, relativeTo: .caption).bold()).lineLimit(1).minimumScaleFactor(0.75)
            }
            Spacer(minLength: 0)
            Button {
                if model.connected { model.disconnect() }
                else if let route { Task { await model.connect(route) } }
            } label: {
                Image(systemName: "power").font(.system(size: 27, weight: .bold))
                    .foregroundColor(up ? .black : .white).frame(width: 56, height: 56)
                    .background(up ? Color.rgb(0x2EE6C5) : Color.white.opacity(0.14), in: Circle())
            }.accessibilityLabel(t(model.connected ? "disconnectAction" : "connectAction"))
                .accessibilityIdentifier("connectionPower")
                .disabled(!model.connected && ((model.busy && model.testJob == nil) || route == nil))
        }.foregroundColor(.white).padding(14)
            .background(LinearGradient(colors: [.rgb(up ? 0x104741 : 0x223352), .rgb(0x141F33)], startPoint: .top, endPoint: .bottom), in: RoundedRectangle(cornerRadius: 28))
            .shadow(color: .black.opacity(0.2), radius: 8, y: 4).padding(.bottom, 6)
    }
    private func routeRow(_ feed: Feed, _ route: Route, chosen: Bool) -> some View {
        let metric = model.partial[route.id] ?? route.metric
        let tint = metric == nil ? p.muted : (metric?.initialOnly == true || metric?.usable == true) ? p.mint : p.danger
        return HStack(spacing: 4) {
            Button {
                withAnimation(reduceMotion ? nil : .easeInOut(duration: 0.26)) {
                    if demonstration { sampleSelection = route.id } else { picked = route.id.uuidString }
                }
            } label: {
                HStack(spacing: 9) {
                    badge(route, selected: chosen).foregroundColor(p.blue)
                    VStack(alignment: .leading, spacing: 5) {
                        HStack(spacing: 4) {
                            if chosen { Image(systemName: "checkmark.circle.fill").foregroundColor(p.mint) }
                            if route.pinned == true { Image(systemName: "pin.fill").foregroundColor(p.blue) }
                            routeTitle(route)
                        }
                        Text(route.protocolLine).lineLimit(1).minimumScaleFactor(0.78)
                            .font(.custom("JetBrainsMono-Regular", size: 11, relativeTo: .caption))
                            .foregroundColor(p.muted).environment(\.layoutDirection, .leftToRight)
                        if let m = metric, !m.initialOnly, !model.measuring.contains(route.id) {
                            Text(m.usable ? "\(t("jitterLabel")) \u{2068}\(jitterValue(m.jitter))\u{2069}" : t("serviceFailedLabel"))
                                .font(.custom("Vazirmatn-Regular", size: 12, relativeTo: .caption)).foregroundColor(tint)
                        }
                    }
                    Spacer(minLength: 0)
                }.contentShape(Rectangle())
            }.accessibilityIdentifier("routeCard").disabled(model.connected)
            Button { model.begin([route]) } label: {
                if model.measuring.contains(route.id) && metric == nil {
                    ProgressView().frame(width: 50, height: 44)
                } else {
                Text(metric.map { $0.ms > 0 ? "\($0.ms) ms" : t("pingTimeout") } ?? t("pingUntested"))
                    .font(metric == nil ? .caption.weight(.medium) : .custom("JetBrainsMono-Regular", size: 12, relativeTo: .caption)).foregroundColor(metric == nil ? p.blue : tint).lineLimit(1)
                    .padding(.horizontal, 8).frame(minWidth: 44, minHeight: 44).tile((metric == nil ? p.blue : tint).opacity(0.1), 12)
                }
            }.frame(minWidth: 44, minHeight: 44).accessibilityIdentifier("routePing").disabled(pingLocked)
            if demonstration {
                Button { details = route } label: { Image(systemName: "info.circle").frame(width: 44, height: 44) }
            } else {
            Menu {
                Button(t("qualityDetails")) { details = route }
                Button(t("actionTestPing")) { model.begin([route]) }.disabled(pingLocked)
                Button(route.pinned == true ? t("actionUnpin") : t("actionPin")) {
                    model.mutate(feed.id) { item in
                        if let i = item.routes.firstIndex(where: { $0.id == route.id }) { item.routes[i].pinned = route.pinned != true }
                    }
                }
                if feed.source == nil {
                    Button(t("actionEdit")) { input = route.link; replaceRoute = route; adding = true }.disabled(locked)
                }
                Button(t("ویرایش نام")) { alias = route.label; editing = route }
                Button(t("actionCopyUri")) { UIPasteboard.general.setItems([["public.utf8-plain-text":route.link]], options: [.localOnly:true, .expirationDate:Date().addingTimeInterval(120)]) }
                Button(t("actionShowQr")) { qr = QRItem(text: route.link) }
                Button(t("actionDelete"), role: .destructive) {
                    if feed.routes.count == 1 { selected = nil }
                    model.mutate(feed.id) { $0.routes.removeAll { $0.id == route.id } }
                    try? FileManager.default.removeItem(at: Store.file("active"))
                }.disabled(locked)
            } label: { Image(systemName: "ellipsis").rotationEffect(.degrees(90)).frame(width: 44, height: 44).contentShape(Rectangle()) }.disabled(model.busy)
            }
        }.padding(.horizontal, 8).padding(.vertical, 10)
            .tile(chosen ? p.tone : p.surface, 18, line: chosen ? p.mint : p.line)
            .overlay(RoundedRectangle(cornerRadius: 18).strokeBorder(chosen ? p.mint : .clear, lineWidth: 2).allowsHitTesting(false))
    }

    @State private var showExpiry = false
    private func traffic(_ feed: Feed) -> some View {
        VStack(spacing: 4) {
            if let info = feed.traffic, info.total > 0 || info.used > 0 {
                if info.total > 0 {
                    let ratio = min(1, Double(info.used)/Double(info.total))
                    GeometryReader { area in
                        ZStack(alignment: .leading) {
                            Capsule().fill(p.raised)
                            Capsule().fill(ratio == 1 ? p.danger : p.mint)
                                .frame(width: area.size.width * ratio)
                        }.animation(reduceMotion ? nil : .easeOut(duration: 0.25), value: ratio)
                    }.frame(height: 3)
                }
                HStack(spacing: 4) {
                    volume("trafficUsed", info.used, .leading)
                    volume("trafficRemaining", info.total > 0 ? max(0, info.total-info.used) : nil, .center)
                    volume("trafficTotal", info.total > 0 ? info.total : nil, .trailing)
                }
                if info.expires > 0 && showExpiry {
                    HStack {
                        Text(t("انقضا")).foregroundColor(p.muted)
                        Spacer()
                        Text(Date(timeIntervalSince1970: Double(info.expires)), format: .dateTime.year().month().day().hour().minute())
                    }.font(.caption)
                }
            } else { Text(t("trafficUnavailable")).font(.caption) }
        }.padding(.horizontal, 12).padding(.vertical, 8).tile(p.surface, 12)
            .onTapGesture { withAnimation(reduceMotion ? nil : .easeOut(duration: 0.18)) { showExpiry.toggle() } }
    }
    private func volume(_ key: String, _ amount: Int64?, _ alignment: Alignment) -> some View {
        let value = amount.map { Traffic.format($0) } ?? "—"
        return HStack(spacing: 3) {
            Text(t(key)).foregroundColor(p.muted)
            Text(value).fontWeight(.semibold).foregroundColor(key == "trafficUsed" ? p.mint : p.ink)
                .environment(\.layoutDirection, .leftToRight)
        }.font(.system(size: 11)).lineLimit(1).minimumScaleFactor(0.78)
            .frame(maxWidth: .infinity, alignment: alignment)
    }
    private func group(_ feed: Feed?) -> some View {
        Button {
            selected = feed?.id
            query = ""
            subscriptions = false
            settings = false
        } label: {
            HStack {
                Image(systemName: selected == feed?.id ? "checkmark.circle.fill" : "folder")
                VStack(alignment: .leading) {
                    Text(feed.map { $0.source == nil ? t("directConfigsFilter") : $0.name } ?? t("allConfigsFilter")).bold().lineLimit(1)
                    if let date = feed?.refreshed { Text(date, style: .relative).font(.custom("Vazirmatn-Regular", size: 12, relativeTo: .caption)) }
                }
                Spacer()
                Text("\(feed?.routes.count ?? model.feeds.reduce(0) { $0 + $1.routes.count })")
            }.foregroundColor(selected == feed?.id ? p.mint : p.ink)
        }
    }
    private var groups: some View {
        VStack(spacing: 10) {
            group(nil).padding().tile(p.surface, 16)
            ForEach(model.feeds) { feed in
                HStack(spacing: 14) {
                    group(feed)
                    if let url = feed.source {
                        Button { Task { await model.add(url) } } label: { Image(systemName: "arrow.clockwise") }.disabled(locked)
                        Button { nextSheet = "qr"; pendingQR = url; subscriptions = false; settings = false } label: { Image(systemName: "qrcode") }
                    }
                    Button { deletion = feed; nextSheet = "delete"; subscriptions = false; settings = false } label: {
                        Image(systemName: "trash").foregroundColor(p.danger)
                    }.disabled(locked)
                }.padding().tile(p.surface, 18)
            }
        }
    }
    @State private var pendingQR = ""
    private func afterSheet() {
        switch nextSheet {
        case "qr": qr = QRItem(text: pendingQR); pendingQR = ""
        case "add": adding = true
        case "examples": examples = true
        case "scan": scanning = true
        case "delete": confirmFeed = true
        case "clean": pendingCleanup = true
        default: break
        }
        nextSheet = ""
    }
    private var chooser: some View {
        ScrollView {
            VStack(spacing: 15) {
                HStack {
                    Text(t("settingsSubscriptions")).font(.custom("Vazirmatn-Regular", size: 17, relativeTo: .headline))
                    Spacer()
                    Button(t("updateAllSubs")) { subscriptions = false; syncAll() }.disabled(locked)
                    icon("plus", "addConfigFab") { nextSheet = "add"; subscriptions = false }.disabled(locked)
                }
                groups
            }.padding().padding(.top)
        }.background(p.canvas.ignoresSafeArea()).presentationDragIndicator(.visible)
    }
    private func section<C: View>(_ key: String, @ViewBuilder content: () -> C) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(t(key)).font(.custom("Vazirmatn-Regular", size: 15, relativeTo: .subheadline).bold()).foregroundColor(p.mint)
            VStack(alignment: .leading, spacing: 14) { content() }
                .frame(maxWidth: .infinity, alignment: .leading).padding().tile(p.surface, 22)
        }
    }
    private var preferences: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                HStack {
                    icon("chevron.backward", "navigateBack") { settings = false }
                    Text(t("tabSettings")).font(.title2.bold())
                }
                section("settingsConnection") {
                    Picker(t("settingsConnection"), selection: Model.simulator ? .constant(true) : $proxyOnly) {
                        Text(t("tunProxy")).tag(false)
                        Text(t("proxyOnly")).tag(true)
                    }.pickerStyle(.segmented).disabled(locked || Model.simulator)
                    if Model.simulator {
                        Text(t("simulatorProxyNote"))
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                    Text(t(Model.simulator || proxyOnly ? "proxyNote" : "tunNote"))
                        .font(.footnote).foregroundStyle(.secondary)
                    if Model.simulator || proxyOnly {
                        Text("SOCKS5 / HTTP  ·  127.0.0.1:10808")
                            .font(.system(.footnote, design: .monospaced))
                            .environment(\.layoutDirection, .leftToRight).textSelection(.enabled)
                    }
                }
                section("settingsAppearance") {
                    Text(t("settingsLanguage"))
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 94))], spacing: 8) {
                            ForEach(Array(["🇮🇷 فارسی","🇬🇧 English","🇮🇶 عراقي","🇷🇺 Русский","🇨🇳 中文"].enumerated()), id: \.offset) { i, name in
                                Button { language = i } label: {
                                    Text(name).font(.subheadline).lineLimit(1).minimumScaleFactor(0.8)
                                        .frame(maxWidth: .infinity, minHeight: 44)
                                        .tile(language == i ? p.tone : p.raised, 12, line: language == i ? p.mint : .clear)
                                }.accessibilityIdentifier("language-\(i)")
                            }
                    }
                    Divider()
                    Text(t("settingsTheme"))
                    Picker(t("settingsTheme"), selection: $theme) {
                        Text(t("themeSystem")).tag(0)
                        Text(t("themeDark")).tag(2)
                        Text(t("themeLight")).tag(1)
                    }.pickerStyle(.segmented)
                }
                section("settingsPingEngine") {
                    Toggle(t("autoPingTitle"), isOn: $onLaunch).accessibilityIdentifier("onLaunch")
                    Divider()
                    Toggle(t("autoSortTitle"), isOn: $sort).accessibilityIdentifier("autoSort")
                }
                section("حریم خصوصی") {
                    privacyPolicyLink
                    Toggle(t("shareQuality"), isOn: $reports)
                        .accessibilityIdentifier("shareQuality")
                        .disabled(model.busy)
                        .onChange(of: reports) { enabled in
                            guard enabled, accepted else { return }
                            Task {
                                let sources = model.feeds.compactMap(\.source)
                                for source in sources {
                                    guard reports, !Task.isCancelled else { break }
                                    if let url = URL(string: source), Grant.trusted(url) {
                                        await model.add(source, quiet: true)
                                    }
                                }
                            }
                        }
                }
            }.padding()
        }.background(p.canvas.ignoresSafeArea())
        .tint(p.mint)
        .preferredColorScheme(theme == 0 ? nil : theme == 1 ? .light : .dark)
    }
    private func quality(_ route: Route) -> some View {
        VStack(spacing: 14) {
            Text(t("qualityDetails")).font(.title2.bold())
            Text(route.label).foregroundColor(p.mint)
            if let m = route.metric {
                LabeledContent(t("firstResponse"), value: ms(m.first))
                LabeledContent(t("medianResponse"), value: ms(m.ms))
                LabeledContent(t("worstResponse"), value: ms(m.worst))
                LabeledContent(t("jitterLabel"), value: jitterValue(m.jitter))
                LabeledContent(t("failedRequests"), value: "\(m.loss)%")
                LabeledContent(t("transferLabel"), value: ms(m.transfer))
            }
            Button(t("actionTestPing")) { details = nil; model.begin([route]) }.buttonStyle(.borderedProminent).disabled(pingLocked)
        }.padding(24).presentationDetents([.medium, .large]).presentationDragIndicator(.visible)
    }
    private func jitterValue(_ value: Int) -> String {
        guard value >= 0 else { return "—" }
        if language == 0 {
            let number = value.formatted(.number.locale(Locale(identifier: "fa_IR")))
            return "\(number) میلی‌ثانیه"
        }
        return ms(value)
    }
    private func ms(_ value: Int?) -> String {
        guard let value, value >= 0 else { return "—" }
        return "\(value) ms"
    }
    private var importForm: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                if replaceRoute == nil {
                    if !manual {
                        Text(t("smartAutoDetectHint")).font(.custom("Vazirmatn-Regular", size: 15, relativeTo: .subheadline))
                        Button { adding = false; paste() } label: {
                            Label(t("smartPasteClipboard"), systemImage: "doc.on.clipboard")
                                .frame(maxWidth: .infinity, minHeight: 44)
                        }.buttonStyle(.borderedProminent).buttonBorderShape(.roundedRectangle(radius: 16))
                        Button { nextSheet = "scan"; adding = false } label: {
                            Label(t("scanQrCode"), systemImage: "qrcode.viewfinder")
                                .frame(maxWidth: .infinity, minHeight: 50).tile(p.tone, 16)
                        }
                        gallery
                        sampleButton
                    }
                    Button(t(manual ? "switchToSmart" : "switchToManual")) { manual.toggle() }
                }
                if manual {
                    ManualEntry { text in
                        input = text
                        manual = false
                    }
                } else {
                Text(t("smartInputPlaceholder")).font(.subheadline).foregroundColor(p.muted)
                TextField("https://", text: $input, axis: .vertical)
                    .lineLimit(3...6).padding().tile(p.surface, 16, line: p.line).environment(\.layoutDirection, .leftToRight)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                Button {
                    let text = input.trimmingCharacters(in: .whitespacesAndNewlines)
                    if let original = replaceRoute {
                        let parsed = Feed.parse(text) { line in line.withCString { VPValid($0) == 1 } }
                        guard parsed.count == 1, let fresh = parsed.first,
                              let parent = model.feeds.first(where: { feed in feed.routes.contains { $0.id == original.id } }) else {
                            model.message = t("لینک کانفیگ معتبر نیست")
                            adding = false
                            return
                        }
                        model.mutate(parent.id) { item in
                            if let i = item.routes.firstIndex(where: { $0.id == original.id }) {
                                item.routes[i] = Route(id: original.id, link: fresh.link, pinned: original.pinned, alias: original.alias)
                            }
                        }
                        adding = false
                        return
                    }
                    input = ""
                    adding = false
                    selected = nil; Task { await model.add(text) }
                } label: {
                    Label(t(replaceRoute == nil ? "smartImportAction" : "saveConfig"), systemImage: "square.and.arrow.down")
                        .frame(maxWidth: .infinity, minHeight: 44)
                }.buttonStyle(.borderedProminent).buttonBorderShape(.roundedRectangle(radius: 16))
                    .disabled(input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
                }.padding(20).textFieldStyle(.roundedBorder)
                    .font(.custom("Vazirmatn-Regular", size: 15, relativeTo: .body))
            }.scrollDismissesKeyboard(.interactively).background(p.canvas)
                .presentationDragIndicator(.visible)
                .navigationTitle(t(replaceRoute == nil ? "smartAutoDetectTitle" : "editConfigTitle"))
                .navigationBarTitleDisplayMode(.inline)
                .toolbar { Button(t("closeAction")) { adding = false }.accessibilityIdentifier("closeImport") }
        }
    }
}

struct ManualEntry: View {
    @AppStorage("language") var language = 0
    private func t(_ key: String) -> String { Words.get(key, language) }
    let output: (String) -> Void
    @State private var scheme = "vless"
    @State private var name = ""
    @State private var host = ""
    @State private var port = "443"
    @State private var key = ""
    @State private var security = "tls"
    @State private var transport = "tcp"
    @State private var sni = ""
    @State private var path = ""
    @State private var publicKey = ""
    @State private var shortID = ""
    @State private var method = "aes-256-gcm"
    @State private var address = ""
    @State private var error = false
    var body: some View {
        Group {
            Picker(t("پروتکل"), selection: $scheme) {
                ForEach(["vless","vmess","trojan","ss","wireguard"], id: \.self) { Text($0.uppercased()) }
            }
            TextField(t("نام"), text: $name)
            Text(t("سرور")).font(.caption).foregroundStyle(.secondary)
            TextField("", text: $host).environment(\.layoutDirection, .leftToRight).accessibilityLabel(t("سرور"))
            Text(t("پورت")).font(.caption).foregroundStyle(.secondary)
            TextField("", text: $port).environment(\.layoutDirection, .leftToRight).accessibilityLabel(t("پورت"))
            Text(t("شناسه، رمز یا کلید خصوصی")).font(.caption).foregroundStyle(.secondary)
            SecureField("", text: $key).environment(\.layoutDirection, .leftToRight).accessibilityLabel(t("شناسه، رمز یا کلید خصوصی"))
            if scheme == "wireguard" {
                Text(t("آدرس داخلی با CIDR")).font(.caption).foregroundStyle(.secondary)
                TextField("", text: $address).environment(\.layoutDirection, .leftToRight).accessibilityLabel(t("آدرس داخلی با CIDR"))
                Text(t("کلید عمومی")).font(.caption).foregroundStyle(.secondary)
                TextField("", text: $publicKey).environment(\.layoutDirection, .leftToRight).accessibilityLabel(t("کلید عمومی"))
            } else if scheme == "ss" {
                Text(t("روش رمزگذاری")).font(.caption).foregroundStyle(.secondary)
                TextField("", text: $method).environment(\.layoutDirection, .leftToRight).accessibilityLabel(t("روش رمزگذاری"))
            } else {
                Picker(t("امنیت"), selection: $security) {
                    ForEach(["none","tls","reality"], id: \.self) { Text($0) }
                }
                Picker(t("انتقال"), selection: $transport) {
                    ForEach(["tcp","ws","grpc","httpupgrade","xhttp"], id: \.self) { Text($0) }
                }
                Text("SNI").font(.caption).foregroundStyle(.secondary)
                TextField("", text: $sni).environment(\.layoutDirection, .leftToRight).accessibilityLabel("SNI")
                Text("Path / Service name").font(.caption).foregroundStyle(.secondary)
                TextField("", text: $path).environment(\.layoutDirection, .leftToRight).accessibilityLabel("Path / Service name")
                if security == "reality" {
                    Text("Public key").font(.caption).foregroundStyle(.secondary)
                    TextField("", text: $publicKey).environment(\.layoutDirection, .leftToRight).accessibilityLabel("Public key")
                    Text("Short ID").font(.caption).foregroundStyle(.secondary)
                    TextField("", text: $shortID).environment(\.layoutDirection, .leftToRight).accessibilityLabel("Short ID")
                }
            }
            if error { Text(t("اطلاعات اتصال را بررسی کنید")).foregroundStyle(.red) }
            Button(t("ساخت لینک")) { generate() }
        }.autocorrectionDisabled().textInputAutocapitalization(.never)
    }
    private func generate() {
        error = true
        guard let number = Int(port), (1...65535).contains(number), !key.isEmpty, !host.isEmpty else { return }
        var c = URLComponents()
        c.scheme = scheme
        c.host = host
        c.port = number
        c.user = scheme == "ss" ? method + ":" + key : key
        c.fragment = name
        var fields = ["type": transport, "security":security, "sni":sni, "path":path]
        if security == "reality" {
            guard !publicKey.isEmpty else { return }
            fields["pbk"] = publicKey
            fields["sid"] = shortID
        }
        if scheme == "wireguard" { fields = ["publickey":publicKey,"address":address] }
        if scheme == "ss" { fields = [:] }
        c.queryItems = fields.filter { !$0.value.isEmpty }.map { URLQueryItem(name: $0.key, value: $0.value) }
        guard let link = c.string, link.withCString({ VPValid($0) == 1 }) else { return }
        error = false
        output(link)
    }
}
