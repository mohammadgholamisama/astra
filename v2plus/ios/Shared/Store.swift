import Foundation

enum Store {
    static func file(_ name: String) throws -> URL {
        let files = FileManager.default
        if name == "feeds" {
            // The extension only reads "active". Saving feeds must work even without a group entitlement.
            let folder = try files.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                       appropriateFor: nil, create: true)
            let local = folder.appendingPathComponent(name)
            if files.fileExists(atPath: local.path) { return local }
            if let legacy = shared(name), files.fileExists(atPath: legacy.path) {
                try files.copyItem(at: legacy, to: local)
                var protected = local
                var values = URLResourceValues()
                values.isExcludedFromBackup = true
                try protected.setResourceValues(values)
            }
            return local
        }
        if let url = shared(name) { return url }
        throw CocoaError(.fileNoSuchFile)
    }
    private static func shared(_ name: String) -> URL? {
        guard let group = Bundle.main.object(forInfoDictionaryKey: "SharedGroup") as? String else { return nil }
        return FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: group)?.appendingPathComponent(name)
    }
    static func save(_ data: Data, _ name: String) throws {
        var url = try file(name)
        try data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try url.setResourceValues(values)
    }
}
