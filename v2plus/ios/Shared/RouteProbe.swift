import Foundation

struct RouteProbe: Codable {
    let link: String
    let timeoutMS: Int
    var pingOnly: Bool? = nil
    let network: UUID
    var valid: Bool {
        (3000...10000).contains(timeoutMS) && link.utf8.count < 32768 &&
        !link.utf8.contains(0) && link.withCString { VPValid($0) == 1 }
    }
}


// Only the signed HTTPS report contract is accepted by the tunnel provider.
struct ProviderReport: Codable {
    let network: UUID
    let grant: Grant
    let body: Data

    init?(_ request: URLRequest, network: UUID) {
        guard let url = request.url, let auth = request.value(forHTTPHeaderField: "Authorization"),
              auth.hasPrefix("Bearer "), let body = request.httpBody, request.httpMethod == "POST" else { return nil }
        self.network = network
        self.grant = Grant(endpoint: url, token: String(auth.dropFirst(7)))
        self.body = body
        guard self.request != nil else { return nil }
    }

    var request: URLRequest? {
        guard grant.valid, !body.isEmpty, body.count <= 128 * 1024 else { return nil }
        var request = URLRequest(url: grant.endpoint, timeoutInterval: 8)
        request.httpMethod = "POST"
        request.httpBody = body
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("Bearer " + grant.token, forHTTPHeaderField: "Authorization")
        return request
    }
}
