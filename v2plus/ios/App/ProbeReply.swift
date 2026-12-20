import Foundation

final class ProbeReply: @unchecked Sendable {
    private let lock = NSLock()
    private var pending: CheckedContinuation<Data?, Never>?
    init(_ pending: CheckedContinuation<Data?, Never>) { self.pending = pending }
    func finish(_ value: Data?) {
        let callback = lock.withLock {
            defer { pending = nil }
            return pending
        }
        callback?.resume(returning: value)
    }
}
