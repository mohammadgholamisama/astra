package com.example.service

import android.content.Context
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.VpnService
import android.os.Build
import android.os.ParcelFileDescriptor
import android.util.Log
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.ConnectionMode
import com.example.domain.geo.ServerGeoResolver
import com.example.domain.ping.RealDelayMeasurement
import com.example.domain.ping.evaluateSamples
import com.example.domain.ping.timedProbeNs
import com.example.domain.ping.transferTimeMs
import android.os.SystemClock
import dagger.hilt.android.qualifiers.ApplicationContext
import io.nekohasekai.libbox.CommandServer
import io.nekohasekai.libbox.CommandServerHandler
import io.nekohasekai.libbox.ConnectionOwner
import io.nekohasekai.libbox.InterfaceUpdateListener
import io.nekohasekai.libbox.Libbox
import io.nekohasekai.libbox.LocalDNSTransport
import io.nekohasekai.libbox.NetworkInterface
import io.nekohasekai.libbox.NetworkInterfaceIterator
import io.nekohasekai.libbox.OverrideOptions
import io.nekohasekai.libbox.PlatformInterface
import io.nekohasekai.libbox.StringIterator
import io.nekohasekai.libbox.SystemProxyStatus
import io.nekohasekai.libbox.TunOptions
import io.nekohasekai.libbox.WIFIState
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.ServerSocket
import java.util.concurrent.TimeUnit
import javax.inject.Inject
import javax.inject.Singleton
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import okhttp3.ConnectionPool
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request

/**
 * Modular tunnel core abstraction injected via Hilt.
 * Supports full-device tunneling and switching configurations while the service is running.
 */
interface TunnelCoreEngine {
    fun isRunning(): Boolean

    suspend fun checkLiveHealthMs(): Int

    fun requestHealthRefresh()

    fun startOrSwitchTunnel(
        vpnService: VpnService,
        config: V2RayConfigEntity,
        connectionMode: ConnectionMode = ConnectionMode.TUN_AND_PROXY,
        excludedPackages: Set<String> = emptySet(),
        scope: CoroutineScope,
        onGeoDetected: ((countryCode: String, isTunnel: Boolean) -> Unit)? = null,
        onTelemetry: (RealDelayMeasurement) -> Unit
    ): Result<Unit>

    fun stopTunnel()
}

/**
 * Production native sing-box (libbox 1.13) VPN core engine:
 * - Returns masterTunPfd.fd DIRECTLY to sing-tun (NEVER dup().detachFd()!) because sing-tun calls
 *   unix.Dup(fd) internally. Closing CommandServer + masterTunPfd drops open /dev/tun fds to 0
 *   so Android immediately tears down the VPN and removes the top status-bar key icon on Disconnect.
 * - Retains the old TUN descriptor until the replacement interface is established.
 * - Tracks the active physical network via ConnectivityManager.requestNetwork() + setUnderlyingNetworks()
 *   and resolves interface indices SELinux-safely so sing-box NEVER receives ifIndex = -1 on Android 11-16.
 * - Verifies REAL end-to-end tunnel traffic via the live core's loopback health inbound.
 */
@Singleton
class AndroidTunCoreEngine @Inject constructor(
    @ApplicationContext private val appContext: Context,
    private val libboxRuntime: LibboxRuntime,
    private val configBuilder: SingBoxConfigBuilder,
    private val baseOkHttpClient: OkHttpClient
) : TunnelCoreEngine {

    companion object {
        private const val TAG = "v2PlusCore"
        const val DEFAULT_LOCAL_PROXY_PORT = 10808
        private val LIVE_PROBE_URLS = listOf(
            "https://www.gstatic.com/generate_204",
            "https://cp.cloudflare.com/generate_204",
            com.example.domain.ping.TRACE_PROBE
        )
        private val LIVE_TRACE_URLS = listOf(
            "https://cp.cloudflare.com/cdn-cgi/trace",
            "https://api.country.is/",
            "https://1.1.1.1/cdn-cgi/trace"
        )
    }

    private val stateLock = Any()

    @Volatile
    private var activeVpnService: VpnService? = null

    @Volatile
    private var masterTunPfd: ParcelFileDescriptor? = null

    @Volatile
    private var pendingOldTunPfd: ParcelFileDescriptor? = null

    @Volatile
    private var commandServer: CommandServer? = null

    @Volatile
    private var running: Boolean = false

    @Volatile
    private var underlyingNetwork: Network? = null

    @Volatile
    private var activeHealthPort: Int = 0

    @Volatile
    private var activeConnectionMode: ConnectionMode = ConnectionMode.TUN_AND_PROXY

    @Volatile
    private var activeExcludedPackages: Set<String> = emptySet()

    @Volatile
    private var lastReportedIfName: String? = null

    @Volatile
    private var lastReportedIfIndex: Int = -1

    @Volatile
    private var lastReportedExpensive: Boolean = false

    @Volatile private var networkRevision = 0L
    @Volatile private var defaultNetworkCallback: ConnectivityManager.NetworkCallback? = null
    private var bridge: XrayBridge? = null
    private var telemetryJob: Job? = null
    private val refreshRequests = Channel<Unit>(Channel.CONFLATED)

    override fun requestHealthRefresh() {
        if (isRunning()) refreshRequests.trySend(Unit)
    }

    override fun isRunning(): Boolean =
        running && commandServer != null && (activeConnectionMode == ConnectionMode.PROXY_ONLY || masterTunPfd != null)

    override suspend fun checkLiveHealthMs(): Int {
        if (!isRunning()) return -1
        return measureLiveInTunnelDelay(activeHealthPort).latencyMs
    }

    override fun startOrSwitchTunnel(
        vpnService: VpnService,
        config: V2RayConfigEntity,
        connectionMode: ConnectionMode,
        excludedPackages: Set<String>,
        scope: CoroutineScope,
        onGeoDetected: ((countryCode: String, isTunnel: Boolean) -> Unit)?,
        onTelemetry: (RealDelayMeasurement) -> Unit
    ): Result<Unit> = runCatching {
        libboxRuntime.ensureInitialized()

        val healthPort = ServerSocket(0).use { it.localPort }
        val nextBridge = XrayBridge.start(appContext, listOf(config))
        try {
            val configJson = configBuilder.build(
                config = config,
                connectionMode = connectionMode,
                localProxyPort = DEFAULT_LOCAL_PROXY_PORT,
                localHealthPort = healthPort,
                bridgeRoute = nextBridge?.routes?.get(config.id)
            )
            // Strict schema validation before touching any live tunnel
            Libbox.checkConfig(configJson)

            synchronized(stateLock) {
                running = false
                telemetryJob?.cancel()
                val wasRunningTun = masterTunPfd != null
                val reuseTun = wasRunningTun &&
                    connectionMode == ConnectionMode.TUN_AND_PROXY &&
                    activeConnectionMode == connectionMode &&
                    activeExcludedPackages == excludedPackages

                activeVpnService = vpnService
                activeConnectionMode = connectionMode
                activeExcludedPackages = excludedPackages

                val physNet = libboxRuntime.findBestPhysicalNetwork()
                underlyingNetwork = physNet
                if (connectionMode == ConnectionMode.TUN_AND_PROXY && physNet != null) {
                    runCatching { vpnService.setUnderlyingNetworks(arrayOf(physNet)) }
                }

                if (wasRunningTun) {
                    // Close old sing-box service FIRST so Go closes its dup'd TUN fd cleanly.
                    runCatching { commandServer?.closeService() }
                    if (connectionMode == ConnectionMode.PROXY_ONLY) {
                        // Switching to Proxy-Only -> immediately tear down TUN & VPN key icon.
                        val oldPfd = masterTunPfd
                        masterTunPfd = null
                        runCatching { oldPfd?.close() }
                        runCatching { vpnService.setUnderlyingNetworks(null) }
                    } else if (!reuseTun) {
                        // Recreate the Android interface only if its app routing policy changed.
                        pendingOldTunPfd = masterTunPfd
                        masterTunPfd = null
                    }
                }

                val server = commandServer ?: createAndStartCommandServer(vpnService).also {
                    commandServer = it
                }

                try {
                    server.startOrReloadService(configJson, OverrideOptions())
                } finally {
                    // Ensure any stashed old TUN fd is always closed after atomic swap
                    val stale = pendingOldTunPfd
                    pendingOldTunPfd = null
                    runCatching { stale?.close() }
                }
                bridge?.close()
                bridge = nextBridge
                activeHealthPort = healthPort
                running = true
            }

            restartTelemetry(config, healthPort, scope, onGeoDetected, onTelemetry)
        } catch (error: Throwable) {
            nextBridge?.close()
            throw error
        }
    }

    override fun stopTunnel() {
        telemetryJob?.cancel()
        telemetryJob = null

        synchronized(stateLock) {
            running = false
            bridge?.close()
            bridge = null
            activeHealthPort = 0
            lastReportedIfName = null
            lastReportedIfIndex = -1
            unregisterNetworkMonitor()

            val srv = commandServer
            commandServer = null
            // Step 1: Close sing-box service FIRST so Go closes its internal unix.Dup() TUN fd
            runCatching { srv?.closeService() }
            runCatching { srv?.close() }

            // Step 2: Close our master ParcelFileDescriptor -> /dev/tun refcount hits 0 immediately
            // and Android OS immediately removes the VPN key icon from the status bar!
            val pfd = masterTunPfd
            masterTunPfd = null
            runCatching { pfd?.close() }

            val stale = pendingOldTunPfd
            pendingOldTunPfd = null
            runCatching { stale?.close() }

            val svc = activeVpnService
            activeVpnService = null
            runCatching { svc?.setUnderlyingNetworks(null) }
        }
    }

    private fun createAndStartCommandServer(vpnService: VpnService): CommandServer {
        val handler = object : CommandServerHandler {
            override fun serviceReload() = Unit
            override fun serviceStop() {
                running = false
            }

            override fun getSystemProxyStatus(): SystemProxyStatus = SystemProxyStatus().apply {
                available = false
                enabled = false
            }

            override fun setSystemProxyEnabled(isEnabled: Boolean) = Unit
            override fun writeDebugMessage(message: String?) {
                if (!message.isNullOrBlank()) {
                    Log.d(TAG, message)
                }
            }
        }

        val platformInterface = AndroidBoxPlatformInterface(vpnService)
        val server = Libbox.newCommandServer(handler, platformInterface)
        server.start()
        return server
    }

    private fun restartTelemetry(
        config: V2RayConfigEntity,
        healthPort: Int,
        scope: CoroutineScope,
        onGeoDetected: ((countryCode: String, isTunnel: Boolean) -> Unit)?,
        onTelemetry: (RealDelayMeasurement) -> Unit
    ) {
        telemetryJob?.cancel()
        telemetryJob = scope.launch(Dispatchers.IO) {
            refreshRequests.tryReceive()
            delay(250L)
            launch {
                var nextTransferCheckMs = 0L
                var transferNetworkRevision = -1L
                while (isActive && running && activeHealthPort == healthPort) {
                    val revision = networkRevision
                    val latencyResult = measureLiveInTunnelDelay(healthPort)
                    val now = SystemClock.elapsedRealtime()
                    if (revision != transferNetworkRevision) {
                        nextTransferCheckMs = 0L
                        transferNetworkRevision = revision
                    }
                    val measured = if (latencyResult.latencyMs > 0 && revision == networkRevision &&
                        now >= nextTransferCheckMs
                    ) {
                        nextTransferCheckMs = now + 30_000L
                        latencyResult.copy(transferMs = measureLiveTransfer(healthPort))
                    } else {
                        latencyResult
                    }
                    if (!isActive || !running || activeHealthPort != healthPort) break
                    if (revision != networkRevision) {
                        delay(1000L)
                        continue
                    }
                    // Report repeated failures too, so a failed search can be retried.
                    onTelemetry(measured)
                    withTimeoutOrNull(if (measured.latencyMs > 0) 12_000L else 1_500L) {
                        refreshRequests.receive()
                    }
                }
            }

            // Verify real exit country & tunnel status once on connect without blocking UI
            if (onGeoDetected != null && healthPort in 1024..65535 && running) {
                val exitCountry = detectLiveExitCountry(healthPort)
                    ?.takeIf { it != ServerGeoResolver.IRAN_CODE }
                if (exitCountry != null) {
                    val entryIsIran = ServerGeoResolver.resolveHostIsIran(config.host)
                    val isTunnel = entryIsIran
                    if (exitCountry != config.countryCode || isTunnel != config.isTunnel) {
                        onGeoDetected(exitCountry, isTunnel)
                    }
                }
            }
        }
    }

    private fun detectLiveExitCountry(healthPort: Int): String? {
        val pool = ConnectionPool(1, 5, TimeUnit.SECONDS)
        val client = baseOkHttpClient.newBuilder()
            .connectionPool(pool)
            .protocols(listOf(Protocol.HTTP_1_1))
            .proxy(Proxy(Proxy.Type.HTTP, InetSocketAddress("127.0.0.1", healthPort)))
            .connectTimeout(2500, TimeUnit.MILLISECONDS)
            .readTimeout(2500, TimeUnit.MILLISECONDS)
            .callTimeout(3200, TimeUnit.MILLISECONDS)
            .followRedirects(false)
            .build()
        return try {
            for (url in LIVE_TRACE_URLS) {
                val code = runCatching {
                    val req = Request.Builder().url(url).get().header("Accept", "text/plain").build()
                    client.newCall(req).execute().use { resp ->
                        if (!resp.isSuccessful) return@use null
                        val src = resp.body?.source() ?: return@use null
                        src.request(1024L)
                        val text = src.buffer.clone().readUtf8(minOf(src.buffer.size, 1024L))
                        ServerGeoResolver.parseTraceCountryCode(text)
                    }
                }.getOrNull()
                if (code != null && code != ServerGeoResolver.IRAN_CODE) return code
            }
            null
        } finally {
            runCatching { pool.evictAll() }
        }
    }

    // Bound a complete health cycle, including all fallbacks and repeated reads.
    private suspend fun measureLiveInTunnelDelay(healthPort: Int): RealDelayMeasurement {
        val unavailable = RealDelayMeasurement(-1, null, 100, 0)
        if (healthPort !in 1024..65535 || !running) return unavailable
        var best = unavailable
        return withTimeoutOrNull(9_000L) {
            probeLiveEndpoints(healthPort) { partial -> best = partial }
        } ?: best
    }

    private suspend fun measureLiveTransfer(healthPort: Int): Int {
        val pool = ConnectionPool(0, 1, TimeUnit.SECONDS)
        val client = baseOkHttpClient.newBuilder()
            .connectionPool(pool)
            .proxy(Proxy(Proxy.Type.HTTP, InetSocketAddress("127.0.0.1", healthPort)))
            .followRedirects(false)
            .followSslRedirects(false)
            .retryOnConnectionFailure(false)
            .build()
        return try {
            transferTimeMs(client, timeoutMs = 3500)
        } finally {
            pool.evictAll()
        }
    }

    private suspend fun probeLiveEndpoints(
        healthPort: Int,
        onPartial: (RealDelayMeasurement) -> Unit
    ): RealDelayMeasurement? {
        val pool = ConnectionPool(2, 10, TimeUnit.SECONDS)
        val client = baseOkHttpClient.newBuilder()
            .connectionPool(pool)
            .protocols(listOf(Protocol.HTTP_1_1))
            .proxy(Proxy(Proxy.Type.HTTP, InetSocketAddress("127.0.0.1", healthPort)))
            .connectTimeout(2200, TimeUnit.MILLISECONDS)
            .readTimeout(2200, TimeUnit.MILLISECONDS)
            .writeTimeout(2200, TimeUnit.MILLISECONDS)
            .callTimeout(2500, TimeUnit.MILLISECONDS)
            .followRedirects(false)
            .followSslRedirects(false)
            .retryOnConnectionFailure(false)
            .build()

        try {
            var bestPartial: RealDelayMeasurement? = null
            for (url in LIVE_PROBE_URLS) {
                if (!running || healthPort != activeHealthPort) return null
                if (timedProbeNs(client, url) == null) continue
                val samples = List(3) {
                    if (!running || healthPort != activeHealthPort) return null
                    delay(65L)
                    timedProbeNs(client, url)
                }
                val result = evaluateSamples(samples)
                if (result.packetLossPct == 0) return result
                val previous = bestPartial
                if (previous == null || result.packetLossPct < previous.packetLossPct) {
                    bestPartial = result
                    onPartial(result)
                }
            }
            return bestPartial
        } finally {
            pool.evictAll()
        }
    }

    private fun unregisterNetworkMonitor() {
        val cb = defaultNetworkCallback ?: return
        defaultNetworkCallback = null
        runCatching {
            val cm = appContext.getSystemService(ConnectivityManager::class.java)
            cm?.unregisterNetworkCallback(cb)
        }
    }

    private inner class AndroidBoxPlatformInterface(
        private val vpnService: VpnService
    ) : PlatformInterface {

        override fun usePlatformAutoDetectInterfaceControl(): Boolean = true

        override fun autoDetectInterfaceControl(fd: Int) {
            val service = activeVpnService ?: vpnService
            if (!service.protect(fd)) {
                throw IllegalStateException("VpnService.protect($fd) failed")
            }
        }

        override fun openTun(options: TunOptions): Int {
            // CRITICAL: sing-tun (tun_linux.go) calls unix.Dup(fd) on the returned integer and
            // does NOT close the original fd! Therefore we MUST return pfd.fd directly (NEVER dup().detachFd()!).
            // - On hot-switch: returning existing.fd reuses the live kernel TUN with ZERO leaked fds.
            // - On disconnect: closeService() closes Go's dup, masterTunPfd.close() closes Kotlin's fd ->
            //   open fd count drops to 0 and Android immediately removes the VPN key icon!
            val existing = masterTunPfd
            if (existing != null) {
                return existing.fd
            }

            val service = activeVpnService ?: vpnService
            val builder = service.Builder()
                .setSession("v2Plus")
                .setMtu(options.mtu.takeIf { it > 0 } ?: 1400)

            var hasIpv4Addr = false
            val v4Addresses = options.inet4Address
            while (v4Addresses != null && v4Addresses.hasNext()) {
                val prefix = v4Addresses.next()
                builder.addAddress(prefix.address(), prefix.prefix())
                hasIpv4Addr = true
            }
            if (!hasIpv4Addr) {
                builder.addAddress("172.19.0.1", 30)
            }

            // Android blocks the unconfigured IPv6 family for VPN apps, including
            // clients with cached AAAA records. Never allow it to bypass the tunnel.
            val dnsAddr = runCatching { options.dnsServerAddress?.value }.getOrNull()
            builder.addDnsServer(if (!dnsAddr.isNullOrBlank()) dnsAddr else "172.19.0.2")
            builder.addRoute("0.0.0.0", 0)

            // Exclude our own app + all user-selected bypassed apps so they never route through TUN!
            runCatching {
                builder.addDisallowedApplication(service.packageName)
            }
            for (pkg in activeExcludedPackages) {
                if (pkg.isNotBlank() && pkg != service.packageName) {
                    runCatching { builder.addDisallowedApplication(pkg) }
                }
            }

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                builder.setMetered(false)
            }

            val pfd = builder.establish()
                ?: throw IllegalStateException("Android VPN permission not granted or revoked")

            masterTunPfd = pfd

            // Close the previous TUN fd right AFTER establishing the new one (atomic zero-gap swap
            // that flushes stale TCP sockets in background apps so they reconnect immediately!)
            val oldStale = pendingOldTunPfd
            pendingOldTunPfd = null
            runCatching { oldStale?.close() }

            // Bind the newly established VPN to the active physical network so Android validates it cleanly
            val physNet = underlyingNetwork ?: libboxRuntime.findBestPhysicalNetwork()
            if (physNet != null) {
                runCatching { service.setUnderlyingNetworks(arrayOf(physNet)) }
            }

            return pfd.fd
        }

        override fun startDefaultInterfaceMonitor(listener: InterfaceUpdateListener) {
            unregisterNetworkMonitor()
            val cm = appContext.getSystemService(ConnectivityManager::class.java) ?: return

            val request = NetworkRequest.Builder()
                .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                .addCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)
                .build()

            // A reloaded core needs an initial update even on the same interface.
            lastReportedIfName = null
            val callback = object : ConnectivityManager.NetworkCallback() {
                private fun refresh(network: Network) {
                    if (defaultNetworkCallback !== this) return
                    handleDefaultNetworkChanged(cm, network, listener)
                }

                override fun onAvailable(network: Network) {
                    refresh(network)
                }

                override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) {
                    refresh(network)
                }

                override fun onLinkPropertiesChanged(network: Network, linkProperties: LinkProperties) {
                    refresh(network)
                }

                override fun onLost(network: Network) {
                    if (defaultNetworkCallback !== this) return
                    if (underlyingNetwork == network) {
                        lastReportedIfName = null
                        underlyingNetwork = null
                        networkRevision++
                        val fallback = libboxRuntime.findBestPhysicalNetwork()?.takeUnless { it == network }
                        if (fallback != null) {
                            handleDefaultNetworkChanged(cm, fallback, listener)
                        } else {
                            runCatching { activeVpnService?.setUnderlyingNetworks(null) }
                            listener.updateDefaultInterface("", -1, false, false)
                        }
                    }
                }
            }

            defaultNetworkCallback = callback
            // requestNetwork tracks ONLY the single best physical default network (Wi-Fi or active Cellular),
            // unlike registerNetworkCallback which fires for secondary/unrouted cellular interfaces.
            val registered = runCatching {
                cm.requestNetwork(request, callback)
                true
            }.getOrDefault(false)
            if (!registered) {
                runCatching { cm.registerNetworkCallback(request, callback) }
            }

            val initialNet = libboxRuntime.findBestPhysicalNetwork()
            if (initialNet != null) {
                handleDefaultNetworkChanged(cm, initialNet, listener)
            }
        }

        override fun closeDefaultInterfaceMonitor(listener: InterfaceUpdateListener?) {
            unregisterNetworkMonitor()
        }

        private fun handleDefaultNetworkChanged(
            cm: ConnectivityManager,
            network: Network,
            listener: InterfaceUpdateListener
        ) {
            val previousNet = underlyingNetwork
            underlyingNetwork = network
            if (previousNet != network) {
                networkRevision++
                requestHealthRefresh()
                runCatching { activeVpnService?.setUnderlyingNetworks(arrayOf(network)) }
            }
            runCatching {
                val lp = cm.getLinkProperties(network)
                val ifName = lp?.interfaceName.orEmpty()
                if (ifName.isEmpty()) return
                val ifIndex = libboxRuntime.resolveInterfaceIndex(ifName, fallbackIndex = 1)
                val caps = cm.getNetworkCapabilities(network)
                val isExpensive = caps?.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED) == false
                // Only notify sing-box when interface actually changed (prevents socket resets on RSSI updates!)
                if (previousNet != network || ifName != lastReportedIfName ||
                    ifIndex != lastReportedIfIndex ||
                    isExpensive != lastReportedExpensive
                ) {
                    listener.updateDefaultInterface(ifName, ifIndex, isExpensive, false)
                    lastReportedIfName = ifName
                    lastReportedIfIndex = ifIndex
                    lastReportedExpensive = isExpensive
                }
            }
        }

        override fun getInterfaces(): NetworkInterfaceIterator {
            val list = mutableListOf<NetworkInterface>()
            runCatching {
                val cm = appContext.getSystemService(ConnectivityManager::class.java)
                val networks = cm?.allNetworks.orEmpty()
                var syntheticIdx = 1
                for (net in networks) {
                    val caps = cm?.getNetworkCapabilities(net) ?: continue
                    if (!caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)) continue
                    val lp = cm.getLinkProperties(net) ?: continue
                    val ifName = lp.interfaceName ?: continue
                    val javaIf = runCatching { java.net.NetworkInterface.getByName(ifName) }.getOrNull()
                    val resolvedIdx = libboxRuntime.resolveInterfaceIndex(ifName, fallbackIndex = syntheticIdx++)

                    val boxIf = NetworkInterface().apply {
                        name = ifName
                        index = resolvedIdx
                        mtu = runCatching { javaIf?.mtu ?: 1500 }.getOrDefault(1500)
                        flags = libboxRuntime.computeInterfaceFlags(javaIf)
                        metered = !caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED)
                        type = when {
                            caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> Libbox.InterfaceTypeWIFI
                            caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> Libbox.InterfaceTypeCellular
                            caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> Libbox.InterfaceTypeEthernet
                            else -> Libbox.InterfaceTypeOther
                        }
                        val addrStrings = lp.linkAddresses.mapNotNull { la ->
                            val hostAddr = la.address?.hostAddress?.substringBefore('%') ?: return@mapNotNull null
                            "$hostAddr/${la.prefixLength}"
                        }
                        addresses = LibboxRuntime.ListStringIterator(addrStrings)
                        val dnsStrings = lp.dnsServers.mapNotNull { it.hostAddress?.substringBefore('%') }
                        dnsServer = LibboxRuntime.ListStringIterator(dnsStrings)
                    }
                    list.add(boxIf)
                }
            }
            return LibboxRuntime.ListNetworkInterfaceIterator(list)
        }

        override fun localDNSTransport(): LocalDNSTransport =
            libboxRuntime.createLocalDnsTransport { underlyingNetwork }

        override fun useProcFS(): Boolean = false

        override fun findConnectionOwner(
            ipProtocol: Int,
            sourceAddress: String?,
            sourcePort: Int,
            destinationAddress: String?,
            destinationPort: Int
        ): ConnectionOwner = ConnectionOwner()

        override fun underNetworkExtension(): Boolean = false

        override fun includeAllNetworks(): Boolean = false

        override fun clearDNSCache() = Unit

        override fun readWIFIState(): WIFIState? = null

        // CRITICAL for Android 14/15/16: supplies trusted root CAs from AndroidCAStore!
        override fun systemCertificates(): StringIterator = libboxRuntime.systemCertificatesIterator()

        override fun sendNotification(notification: io.nekohasekai.libbox.Notification?) = Unit
    }
}
