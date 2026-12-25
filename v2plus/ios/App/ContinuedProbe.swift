import BackgroundTasks

@available(iOS 26.0, *)
@MainActor
final class ContinuedProbe {
    static let shared = ContinuedProbe()
    private let identifier = Bundle.main.bundleIdentifier! + ".quality.batch"
    private var running: BGContinuedProcessingTask?
    private var stop: (() -> Void)?
    private var count = 0
    private var completed = 0
    private var registered = false

    func register() {
        if !registered {
            registered = BGTaskScheduler.shared.register(forTaskWithIdentifier: identifier, using: .main) { task in
                MainActor.assumeIsolated {
                    guard let job = task as? BGContinuedProcessingTask, self.stop != nil else {
                        task.setTaskCompleted(success: false)
                        return
                    }
                    self.running = job
                    job.progress.totalUnitCount = Int64(self.count)
                    job.progress.completedUnitCount = Int64(self.completed)
                    job.expirationHandler = { [weak job] in
                        DispatchQueue.main.async {
                            guard let job, self.running === job else { return }
                            self.stop?()
                            self.finish(success: false)
                        }
                    }
                }
            }
        }
    }

    func start(title: String, count: Int, stop: @escaping () -> Void) {
        guard registered else { return }
        self.stop = stop
        self.count = count
        completed = 0
        let request = BGContinuedProcessingTaskRequest(identifier: identifier, title: title, subtitle: "v2Plus")
        request.strategy = .queue
        do { try BGTaskScheduler.shared.submit(request) }
        catch { self.stop = nil }
    }
    var active: Bool { running != nil }
    func resize(_ value: Int) {
        count = value
        running?.progress.totalUnitCount = Int64(value)
    }
    func update(_ value: Int) {
        completed = min(value, count - 1)
        running?.progress.completedUnitCount = Int64(completed)
    }
    func finish(success: Bool) {
        guard stop != nil else { return }
        stop = nil
        if let job = running {
            running = nil
            if success { job.progress.completedUnitCount = Int64(count) }
            job.setTaskCompleted(success: success)
        } else {
            BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: identifier)
        }
    }
}
