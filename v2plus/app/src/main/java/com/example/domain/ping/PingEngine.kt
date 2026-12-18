package com.example.domain.ping

import android.content.Context
import com.example.service.XrayBridge
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.ParcelFileDescriptor
import android.os.SystemClock
import android.util.Log
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.TargetService
import com.example.domain.geo.ServerGeoResolver
import com.example.service.LibboxRuntime
import com.example.service.SingBoxConfigBuilder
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
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.ServerSocket
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import javax.inject.Inject
import javax.inject.Singleton
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.delay
import kotlinx.coroutines.selects.select
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import okhttp3.ConnectionPool
import okhttp3.Dispatcher
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request

class ProbeUnavailableException : java.io.IOException()

data class RealDelayMeasurement(
    val latencyMs: Int,
    val jitterMs: Int?,
    val packetLossPct: Int,
    val stabilityScore: Int,
    val countryCode: String? = null,
    val isTunnel: Boolean? = null,
    val firstResponseMs: Int? = null,
    val worstMs: Int? = null,
    val transferMs: Int? = null,
    val physicalNetwork: Network? = null
)

@Singleton
class PingEngine @Inject constructor(
    @ApplicationContext private val appContext: Context,
    private val libboxRuntime: LibboxRuntime,
    private val configBuilder: SingBoxConfigBuilder,
    private val baseOkHttpClient: OkHttpClient
) {

    companion object {
        private const val TAG = "v2PlusPing"
        private const val MAX_CONCURRENT_PROBES = 6
        private const val PROBE_CHUNK_SIZE = MAX_CONCURRENT_PROBES * 3
        const val PING_FAILED = -1

        private const val ENDPOINT_STAGGER_MS = 350L

        // Verify real HTTPS responses through the candidate before testing quality.
        private val ENDPOINTS_GENERAL = listOf(
            "https://www.gstatic.com/generate_204",
            "https://cp.cloudflare.com/generate_204",
            "https://www.google.com/generate_204",
            TRACE_PROBE
        )

        private val traces = listOf("https://cp.cloudflare.com/cdn-cgi/trace", "https://api.country.is/")
    }

    private val probeSessionMutex = Mutex()
    private val recoverySessionMutex = Mutex()

    private val probeDispatcher: Dispatcher = Dispatcher().apply {
        maxRequests = 48
        maxRequestsPerHost = 24
    }

    /** Recheck cached choices and sample across the subscription, including later regions. */
    suspend fun findVerifiedConfig(
        configs: List<V2RayConfigEntity>,
        timeoutMs: Int,
        useFirstVerified: Boolean = false,
        maxTransferMs: Int? = null,
        stillNeeded: () -> Boolean = { true }
    ): Pair<V2RayConfigEntity, RealDelayMeasurement>? = withContext(Dispatchers.IO) {
        val candidates = orderedCandidates(configs, MAX_CONCURRENT_PROBES)
        for (chunk in candidates.chunked(MAX_CONCURRENT_PROBES)) {
            currentCoroutineContext().ensureActive()
            if (!stillNeeded() || libboxRuntime.findBestPhysicalNetwork() == null) break
            val verified = java.util.concurrent.ConcurrentHashMap<Long, RealDelayMeasurement>()
            val configsById = chunk.associateBy { it.id }
            val best = try {
                coroutineScope {
                    val first = CompletableDeferred<Pair<V2RayConfigEntity, RealDelayMeasurement>>()
                    val scan = async {
                        measureBatch(chunk, timeoutMs, TargetService.GENERAL, quickCheck = true,
                            onStartItem = {}, onResult = { id, measurement ->
                                val transfer = measurement.transferMs ?: 0
                                if (measurement.latencyMs > 0 && measurement.packetLossPct == 0 &&
                                    transfer > 0 && (maxTransferMs == null || transfer <= maxTransferMs)
                                ) {
                                    verified[id] = measurement
                                    first.complete(configsById.getValue(id) to measurement)
                                }
                            })
                    }
                    val earlyResult: Pair<V2RayConfigEntity, RealDelayMeasurement>? = if (useFirstVerified) {
                        select {
                            first.onAwait { it }
                            scan.onAwait { null }
                        }
                    } else {
                        scan.await()
                        null
                    }
                    if (earlyResult != null) {
                        scan.cancel()
                        earlyResult
                    } else {
                        verified.entries.minByOrNull { (_, m) ->
                            connectionCost(m.latencyMs, m.jitterMs, m.packetLossPct, m.transferMs, m.firstResponseMs, m.worstMs)
                        }?.let { (id, measurement) -> configsById.getValue(id) to measurement }
                    }
                }
            } catch (_: java.io.IOException) {
                return@withContext null
            }
            if (best != null) return@withContext best
        }
        null
    }

    suspend fun measureStability(
        config: V2RayConfigEntity,
        timeoutMs: Int = 6000,
        targetService: TargetService = TargetService.GENERAL
    ): RealDelayMeasurement = withContext(Dispatchers.IO) {
        var result = RealDelayMeasurement(PING_FAILED, null, 100, 0)
        measureBatch(
            configs = listOf(config),
            timeoutMs = timeoutMs,
            targetService = targetService,
            onStartItem = {},
            onResult = { _, measurement -> result = measurement }
        )
        result
    }

    suspend fun measureBatch(
        configs: List<V2RayConfigEntity>,
        timeoutMs: Int,
        targetService: TargetService,
        quickCheck: Boolean = false,
        onStartItem: (Long) -> Unit,
        onResult: suspend (configId: Long, measurement: RealDelayMeasurement) -> Unit
    ) = withContext(Dispatchers.IO) {
        if (configs.isEmpty()) return@withContext
        val network = libboxRuntime.findBestPhysicalNetwork() ?: throw ProbeUnavailableException()
        libboxRuntime.ensureInitialized()

        // Balanced timeout budget: reliable handshake on real servers, fast failure on dead servers
        val effectiveTimeout = timeoutMs.coerceIn(3000, 10000)

        // Let an automatic recovery check run between chunks of a long manual scan.
        for (chunk in configs.chunked(PROBE_CHUNK_SIZE)) {
            currentCoroutineContext().ensureActive()
            val reported = java.util.concurrent.ConcurrentHashMap.newKeySet<Long>()
            var retries = 0
            while (reported.size < chunk.size) {
                try {
                    (if (quickCheck) recoverySessionMutex else probeSessionMutex).withLock {
                        if (!libboxRuntime.isPhysicalNetworkAvailable(network)) throw ProbeUnavailableException()
                        val platform = ProbePlatformInterface(network)
                        val probeServer = createProbeServer(platform) ?: throw ProbeUnavailableException()
                        try {
                            processChunkWithFaultIsolation(
                                server = probeServer,
                                chunk = chunk.filterNot { it.id in reported },
                                timeoutMs = effectiveTimeout,
                                sampleCount = if (quickCheck) 3 else if (configs.size == 1) 9 else 5,
                                onStartItem = onStartItem,
                                onResult = { id, measurement ->
                                    currentCoroutineContext().ensureActive()
                                    if (platform.bindingFailed.get() || !libboxRuntime.isPhysicalNetworkAvailable(network)) {
                                        throw ProbeUnavailableException()
                                    }
                                    onResult(id, measurement.copy(physicalNetwork = network))
                                    reported.add(id)
                                }
                            )
                        } finally {
                            runCatching { probeServer.closeService() }
                            runCatching { probeServer.close() }
                        }
                    }
                } catch (unavailable: ProbeUnavailableException) {
                    if (quickCheck || retries++ >= 3) throw unavailable
                    delay(1_000L * retries)
                }
            }
        }
    }

    private suspend fun processChunkWithFaultIsolation(
        server: CommandServer,
        chunk: List<V2RayConfigEntity>,
        timeoutMs: Int,
        sampleCount: Int,
        onStartItem: (Long) -> Unit,
        onResult: suspend (Long, RealDelayMeasurement) -> Unit
    ) {
        if (chunk.isEmpty()) return

        val allocatedPorts = allocateDistinctFreeLocalPorts(chunk.size)
        val configPortPairs = chunk.mapIndexed { idx, cfg -> cfg to allocatedPorts[idx] }
        val portByConfigId = configPortPairs.associate { (cfg, port) -> cfg.id to port }
        val bridge = try {
            XrayBridge.start(appContext, chunk)
        } catch (error: Exception) {
            if (chunk.size == 1) {
                onResult(chunk.single().id, RealDelayMeasurement(PING_FAILED, null, 100, 0))
                return
            }
            for (part in chunk.chunked((chunk.size + 1) / 2)) {
                processChunkWithFaultIsolation(server, part, timeoutMs, sampleCount, onStartItem, onResult)
            }
            return
        }
        try {
            val (probeJson, includedIds) = configBuilder.buildBatchProbeConfig(configPortPairs, bridge?.routes.orEmpty())

            val unparseable = chunk.filter { it.id !in includedIds }
            for (cfg in unparseable) {
                onStartItem(cfg.id)
                onResult(cfg.id, RealDelayMeasurement(PING_FAILED, null, 100, 0))
            }

            val validConfigs = chunk.filter { it.id in includedIds }
            if (validConfigs.isEmpty()) return

            val started = runCatching {
                Libbox.checkConfig(probeJson)
                server.startOrReloadService(probeJson, OverrideOptions())
                true
            }.onFailure { err ->
                Log.w(TAG, "Chunk(${validConfigs.size}) startOrReloadService failed: ${err.message}")
            }.getOrDefault(false)

            if (!started) {
                bridge?.close()
                if (validConfigs.size == 1) {
                    val badCfg = validConfigs.first()
                    onStartItem(badCfg.id)
                    onResult(badCfg.id, RealDelayMeasurement(PING_FAILED, null, 100, 0))
                    return
                }
                val mid = validConfigs.size / 2
                processChunkWithFaultIsolation(
                    server = server,
                    chunk = validConfigs.subList(0, mid),
                    timeoutMs = timeoutMs,
                    sampleCount = sampleCount,
                    onStartItem = onStartItem,
                    onResult = onResult
                )
                processChunkWithFaultIsolation(
                    server = server,
                    chunk = validConfigs.subList(mid, validConfigs.size),
                    timeoutMs = timeoutMs,
                    sampleCount = sampleCount,
                    onStartItem = onStartItem,
                    onResult = onResult
                )
                return
            }

            // Brief settle for sing-box loopback listeners before firing parallel probes
            delay(80L)

            try {
                coroutineScope {
                    val semaphore = Semaphore(MAX_CONCURRENT_PROBES)
                    validConfigs.map { cfg ->
                        async(Dispatchers.IO) {
                            semaphore.withPermit {
                                onStartItem(cfg.id)
                                val port = portByConfigId[cfg.id] ?: -1
                                val measurement = if (port > 0) {
                                    probeConfigThroughLocalProxy(
                                        config = cfg,
                                        localPort = port,
                                        timeoutMs = if (bridge?.routes?.containsKey(cfg.id) == true) maxOf(timeoutMs, 8000) else timeoutMs,
                                        sampleCount = sampleCount,
                                    )
                                } else {
                                    RealDelayMeasurement(PING_FAILED, null, 100, 0)
                                }
                                onResult(cfg.id, measurement)
                            }
                        }
                    }.awaitAll()
                }
            } finally {
                runCatching { server.closeService() }
            }
        } finally {
            bridge?.close()
        }
    }

    private suspend fun probeConfigThroughLocalProxy(
        config: V2RayConfigEntity,
        localPort: Int,
        timeoutMs: Int,
        sampleCount: Int
    ): RealDelayMeasurement {
        val pool = ConnectionPool(2, 15, TimeUnit.SECONDS)
        val proxyClient = baseOkHttpClient.newBuilder()
            .dispatcher(probeDispatcher)
            .connectionPool(pool)
            .protocols(listOf(Protocol.HTTP_1_1))
            .proxy(Proxy(Proxy.Type.HTTP, InetSocketAddress("127.0.0.1", localPort)))
            .connectTimeout(timeoutMs.toLong(), TimeUnit.MILLISECONDS)
            .readTimeout(timeoutMs.toLong(), TimeUnit.MILLISECONDS)
            .writeTimeout(timeoutMs.toLong(), TimeUnit.MILLISECONDS)
            .callTimeout(timeoutMs.toLong(), TimeUnit.MILLISECONDS)
            .followRedirects(false)
            .followSslRedirects(false)
            .retryOnConnectionFailure(false)
            .build()

        try {
            val first = firstReachableEndpoint(proxyClient)
                ?: return RealDelayMeasurement(PING_FAILED, null, 100, 0)
            val attempts = ArrayList<Long?>(sampleCount)
            var failures = 0
            repeat(sampleCount) {
                delay(70L)
                val sample = timedProbeNs(proxyClient, first.url)
                attempts.add(sample)
                if (sample == null && ++failures > sampleCount / 3) {
                    // This series cannot pass quality checks. Preserve the observed ping.
                    return incompleteProbe(first.latencyNs, first.elapsedMs, attempts)
                }
            }

            val timing = evaluateSamples(attempts)
            val metrics = timing.withTransfer(first.elapsedMs, transferTimeMs(proxyClient, timeoutMs))
            if (sampleCount == 3) return metrics

            return withExitInfo(config, proxyClient, metrics)
        } finally {
            runCatching { pool.evictAll() }
        }
    }

    private data class EndpointProbe(val url: String, val latencyNs: Long, val elapsedMs: Int)

    private suspend fun firstReachableEndpoint(client: OkHttpClient): EndpointProbe? {
        suspend fun probe(url: String): EndpointProbe? {
            val start = SystemClock.elapsedRealtime()
            val latency = timedProbeNs(client, url) ?: return null
            return EndpointProbe(url, latency, (SystemClock.elapsedRealtime() - start).toInt().coerceAtLeast(1))
        }

        return coroutineScope {
            // Give fast connections a head start. Each fallback retains the full
            // configured timeout, but they no longer wait for a previous timeout.
            val pending = ENDPOINTS_GENERAL.mapIndexed { index, url ->
                async {
                    delay(index * ENDPOINT_STAGGER_MS)
                    probe(url)
                }
            }.toMutableList()
            try {
                while (pending.isNotEmpty()) {
                    val (task, result) = select {
                        pending.forEach { task -> task.onAwait { result -> task to result } }
                    }
                    if (result != null) return@coroutineScope result
                    pending.remove(task)
                }
                null
            } finally {
                pending.forEach { it.cancel() }
            }
        }
    }

    private suspend fun withExitInfo(
        config: V2RayConfigEntity, proxyClient: OkHttpClient, metrics: RealDelayMeasurement
    ): RealDelayMeasurement {
        currentCoroutineContext().ensureActive()
        val entryIsIran = ServerGeoResolver.resolveHostIsIran(config.host)
        val liveExitCountry = detectExitCountryThroughProxy(proxyClient)
            ?.takeIf { it != ServerGeoResolver.IRAN_CODE }
        val resolvedCountry = liveExitCountry
            ?: config.countryCode?.takeIf { it != ServerGeoResolver.IRAN_CODE }
        return metrics.copy(countryCode = resolvedCountry, isTunnel = entryIsIran && liveExitCountry != null)
    }

    private suspend fun detectExitCountryThroughProxy(proxyClient: OkHttpClient): String? {
        val traceClient = proxyClient.newBuilder()
            .connectTimeout(2200L, TimeUnit.MILLISECONDS)
            .readTimeout(2200L, TimeUnit.MILLISECONDS)
            .callTimeout(2600L, TimeUnit.MILLISECONDS)
            .build()

        for (url in traces) {
            val result = fetchCountry(traceClient, url)
            if (result != null) return result
        }
        return null
    }

    private suspend fun fetchCountry(traceClient: OkHttpClient, url: String): String? {
        val request = Request.Builder().url(url).header("Accept", "text/plain").build()
        return try {
            traceClient.newCall(request).readProbe { response ->
                if (!response.isSuccessful) return@readProbe null
                val source = response.body?.source() ?: return@readProbe null
                source.request(1024)
                ServerGeoResolver.parseTraceCountryCode(source.readUtf8(minOf(source.buffer.size, 1024L)))
            }
        } catch (_: java.io.IOException) {
            null
        }
    }

    private fun createProbeServer(platform: PlatformInterface): CommandServer? {
        return runCatching {
            val handler = object : CommandServerHandler {
                override fun serviceReload() = Unit
                override fun serviceStop() = Unit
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

            val server = Libbox.newCommandServer(handler, platform)
            val started = runCatching {
                server.startWithTemporaryPort()
                true
            }.getOrElse { err ->
                Log.w(TAG, "startWithTemporaryPort failed, falling back to start(): ${err.message}")
                runCatching {
                    server.start()
                    true
                }.getOrDefault(false)
            }
            if (!started) {
                runCatching { server.close() }
                return null
            }
            server
        }.onFailure { err ->
            Log.e(TAG, "createProbeServer failed: ${err.message}", err)
        }.getOrNull()
    }

    private fun allocateDistinctFreeLocalPorts(count: Int): List<Int> {
        val loopback = InetAddress.getByName("127.0.0.1")
        val sockets = ArrayList<ServerSocket>(count)
        return try {
            repeat(count) {
                sockets.add(ServerSocket(0, 1, loopback))
            }
            sockets.map { it.localPort }
        } finally {
            sockets.forEach { s -> runCatching { s.close() } }
        }
    }

    private inner class ProbePlatformInterface(private val network: Network) : PlatformInterface {
        val bindingFailed = AtomicBoolean()

        override fun usePlatformAutoDetectInterfaceControl(): Boolean = true

        override fun autoDetectInterfaceControl(fd: Int) {
            try {
                if (!libboxRuntime.isPhysicalNetworkAvailable(network) || !libboxRuntime.protectProbeSocket(fd)) {
                    throw ProbeUnavailableException()
                }
                // Bind every upstream socket, including protocol handshakes, to the
                // physical network. The local HTTP ingress never uses another VPN.
                ParcelFileDescriptor.fromFd(fd).use { socket ->
                    network.bindSocket(socket.fileDescriptor)
                }
            } catch (error: java.io.IOException) {
                bindingFailed.set(true)
                throw error
            } catch (error: SecurityException) {
                bindingFailed.set(true)
                throw error
            }
        }

        override fun openTun(options: TunOptions?): Int = -1

        override fun startDefaultInterfaceMonitor(listener: InterfaceUpdateListener?) {
            if (listener == null) return
            runCatching {
                val cm = appContext.getSystemService(ConnectivityManager::class.java) ?: return
                val lp = cm.getLinkProperties(network) ?: return
                val ifName = lp.interfaceName.orEmpty()
                if (ifName.isEmpty()) return
                val ifIndex = libboxRuntime.resolveInterfaceIndex(ifName, fallbackIndex = 1)
                val caps = cm.getNetworkCapabilities(network)
                val isExpensive = caps?.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED) == false
                listener.updateDefaultInterface(ifName, ifIndex, isExpensive, false)
            }
        }

        override fun closeDefaultInterfaceMonitor(listener: InterfaceUpdateListener?) = Unit

        override fun getInterfaces(): NetworkInterfaceIterator {
            val list = mutableListOf<NetworkInterface>()
            runCatching {
                val cm = appContext.getSystemService(ConnectivityManager::class.java)
                var syntheticIdx = 1
                for (net in cm?.allNetworks.orEmpty()) {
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
            libboxRuntime.createLocalDnsTransport { network }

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
        override fun systemCertificates(): StringIterator = libboxRuntime.systemCertificatesIterator()
        override fun sendNotification(notification: io.nekohasekai.libbox.Notification?) = Unit
    }
}
