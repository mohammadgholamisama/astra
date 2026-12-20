import Foundation
import Network

final class NetworkWatch: @unchecked Sendable {
    private let monitor = NWPathMonitor()
    private let lock = NSLock()
    private var generation = 0
    private var currentToken: UUID?
    var token: UUID? { lock.withLock { currentToken } }
    var revision: Int { lock.withLock { generation } }
    init() {
        monitor.pathUpdateHandler = { [weak self] path in
            guard let self else { return }
            self.lock.withLock {
                self.generation += 1
                self.currentToken = path.status == .satisfied ? UUID() : nil
            }
        }
        monitor.start(queue: DispatchQueue(label: "v2plus.network"))
    }
    deinit { monitor.cancel() }
}
