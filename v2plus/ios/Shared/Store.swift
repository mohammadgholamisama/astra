import Foundation

enum Store {
    static func file(_ name: String) throws -> URL {
        if let group = Bundle.main.object(forInfoDictionaryKey: "SharedGroup") as? String,
           let root = FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: group) {
            return root.appendingPathComponent(name)
        }
        #if targetEnvironment(simulator)
        // The simulator may run without a provisioned app group. Keep UI test data
        // inside its sandbox. Real tunnel configurations still require the shared group.
        if name == "feeds" {
            let root = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                                   appropriateFor: nil, create: true)
            return root.appendingPathComponent(name)
        }
        #endif
        throw CocoaError(.fileNoSuchFile)
    }
    static func save(_ data: Data, _ name: String) throws {
        var url = try file(name)
        try data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try url.setResourceValues(values)
    }
}
