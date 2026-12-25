import NetworkExtension
import Darwin

final class PacketTunnelProvider: NEPacketTunnelProvider {
    private let queue = DispatchQueue(label: "v2plus.packet")
    private let network = NetworkWatch()
    private let probes = ProbeQueue.make(limit: ProbeQueue.tunnelLimit)
    private var reader: DispatchSourceRead?
    private var socket: Int32 = -1

    override func startTunnel(options: [String : NSObject]?, completionHandler: @escaping (Error?) -> Void) {
        let settings = NEPacketTunnelNetworkSettings(tunnelRemoteAddress: "127.0.0.1")
        let ipv4 = NEIPv4Settings(addresses: ["198.18.0.2"], subnetMasks: ["255.255.255.252"])
        ipv4.includedRoutes = [.default()]
        settings.ipv4Settings = ipv4
        let ipv6 = NEIPv6Settings(addresses: ["fd12:3456::2"], networkPrefixLengths: [64])
        ipv6.includedRoutes = [.default()]
        settings.ipv6Settings = ipv6
        settings.dnsSettings = NEDNSSettings(servers: ["1.1.1.1", "8.8.8.8"])
        settings.mtu = 1280
        setTunnelNetworkSettings(settings) { [self] error in
            if let error { completionHandler(error); return }
            self.queue.async {
                do {
                    let link = try (options?["route"] as? String) ?? String(contentsOf: Store.file("active"), encoding: .utf8)
                    var pair: [Int32] = [-1, -1]
                    guard socketpair(AF_UNIX, SOCK_DGRAM, 0, &pair) == 0 else { throw POSIXError(.ENOBUFS) }
                    let fd = pair[0]
                    guard fcntl(fd, F_SETFL, O_NONBLOCK) == 0,
                          link.withCString({ VPStart($0, pair[1]) }) == 0 else {
                        close(fd)
                        throw POSIXError(.EINVAL)
                    }
                    self.socket = fd
                    let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: self.queue)
                    source.setEventHandler { [weak self] in
                        var bytes = [UInt8](repeating: 0, count: 65540)
                        for _ in 0..<64 {
                            let n = recv(fd, &bytes, 65540, 0)
                            if n <= 4 { break }
                            self?.packetFlow.writePackets([Data(bytes[4..<n])], withProtocols: [NSNumber(value: bytes[3])])
                        }
                    }
                    source.setCancelHandler { close(fd) }
                    self.reader = source
                    source.resume()
                    self.pump()
                    completionHandler(nil)
                } catch { completionHandler(error) }
            }
        }
    }

    private func pump() {
        packetFlow.readPackets { packets, families in
            self.queue.async {
                guard self.socket >= 0 else { return }
                for (packet, family) in zip(packets, families) {
                    var bytes = Data([0,0,0,family.uint8Value])
                    bytes.append(packet)
                    _ = bytes.withUnsafeBytes { send(self.socket, $0.baseAddress, $0.count, 0) }
                }
                self.pump()
            }
        }
    }

    override func handleAppMessage(_ messageData: Data, completionHandler: ((Data?) -> Void)? = nil) {
        if messageData == Data("stop-probes".utf8) {
            VPCancelProbes()
            completionHandler?(nil)
            return
        }
        if messageData == Data("quality-network".utf8) {
            completionHandler?(network.token.flatMap { try? JSONEncoder().encode($0) })
            return
        }
        if messageData != Data("ping".utf8) {
            if messageData.count <= 65536,
               let request = try? JSONDecoder().decode(RouteProbe.self, from: messageData),
               request.valid, network.token == request.network {
                // Provider sockets use the underlying network, independently of the live Xray instance.
                probes.addOperation {
                    guard self.network.token == request.network else { completionHandler?(nil); return }
                    let value = Metric.probe(request.link, timeoutMS: request.timeoutMS, pingOnly: request.pingOnly == true)
                    completionHandler?(self.network.token == request.network ? try? JSONEncoder().encode(value) : nil)
                }
            } else if messageData.count <= 180 * 1024,
                      let report = try? JSONDecoder().decode(ProviderReport.self, from: messageData),
                      let request = report.request {
                Task {
                    guard self.network.token == report.network else {
                        completionHandler?(try? JSONEncoder().encode(409))
                        return
                    }
                    let configuration = URLSessionConfiguration.ephemeral
                    configuration.connectionProxyDictionary = [:]
                    configuration.timeoutIntervalForResource = 10
                    let session = URLSession(configuration: configuration, delegate: NoRedirect(), delegateQueue: nil)
                    defer { session.finishTasksAndInvalidate() }
                    let status = await Quality.sendOnce(request, session: session)
                    let result = self.network.token == report.network ? status : 409
                    completionHandler?(result.flatMap { try? JSONEncoder().encode($0) })
                }
            } else {
                completionHandler?(nil)
            }
            return
        }
        DispatchQueue.global(qos: .utility).async {
            completionHandler?(Data(String(VPLive()).utf8))
        }
    }

    override func stopTunnel(with reason: NEProviderStopReason, completionHandler: @escaping () -> Void) {
        queue.async {
            if self.socket >= 0 {
                shutdown(self.socket, SHUT_RDWR)
                self.socket = -1
                self.reader?.cancel()
                self.reader = nil
                VPStop()
            }
            completionHandler()
        }
    }
}
