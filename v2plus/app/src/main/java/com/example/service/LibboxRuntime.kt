package com.example.service

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.VpnService
import android.util.Base64
import dagger.hilt.android.qualifiers.ApplicationContext
import io.nekohasekai.libbox.ExchangeContext
import io.nekohasekai.libbox.Libbox
import io.nekohasekai.libbox.LocalDNSTransport
import io.nekohasekai.libbox.NetworkInterface
import io.nekohasekai.libbox.NetworkInterfaceIterator
import io.nekohasekai.libbox.SetupOptions
import io.nekohasekai.libbox.StringIterator
import java.io.File
import java.net.Inet4Address
import java.net.Inet6Address
import java.net.InetAddress
import java.security.KeyStore
import java.security.cert.X509Certificate
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicReference
import javax.inject.Inject
import javax.inject.Singleton

/**
 * Shared thread-safe sing-box (libbox) runtime bootstrapper:
 * - Initializes Libbox.setup() once with Android stack fix and Go memory limits.
 * - Exports Android's system trusted Root CAs (AndroidCAStore) as PEM strings so Go's TLS
 *   verification succeeds on Android 14/15/16 (where certs moved to APEX Conscrypt).
 * - Provides non-VPN physical network lookup and LocalDNSTransport shared by both the
 *   VPN tunnel and the Real Delay probe engine.
 */
@Singleton
class LibboxRuntime @Inject constructor(
    @ApplicationContext private val appContext: Context
) {
    companion object {
        private var initialized = false

        // Go net.Flags bitmask expected by sing-box control.NetworkInterface
        private const val GO_FLAG_UP = 1 shl 0
        private const val GO_FLAG_BROADCAST = 1 shl 1
        private const val GO_FLAG_LOOPBACK = 1 shl 2
        private const val GO_FLAG_POINT_TO_POINT = 1 shl 3
        private const val GO_FLAG_MULTICAST = 1 shl 4
        private const val GO_FLAG_RUNNING = 1 shl 5
    }

    private val dnsExecutor = Executors.newFixedThreadPool(6)

    private val cachedSystemCertificates: List<String> by lazy {
        loadAndroidSystemCaCertificates()
    }

    fun ensureInitialized() {
        synchronized(Companion) {
            if (initialized) return
            val baseDir = File(appContext.filesDir, "singbox").apply { mkdirs() }
            val workDir = File(baseDir, "working").apply { mkdirs() }
            val tempDir = File(appContext.cacheDir, "singbox_tmp").apply { mkdirs() }

            val setupOptions = SetupOptions().apply {
                basePath = baseDir.absolutePath
                workingPath = workDir.absolutePath
                tempPath = tempDir.absolutePath
                fixAndroidStack = true
                logMaxLines = 300
                debug = false
            }
            Libbox.setup(setupOptions)
            Libbox.setMemoryLimit(true)
            initialized = true
        }
    }

    fun systemCertificatesIterator(): StringIterator = ListStringIterator(cachedSystemCertificates)

    private val probeVpn = AtomicReference<VpnService?>()

    fun registerProbeVpn(service: VpnService) {
        probeVpn.set(service)
    }

    fun unregisterProbeVpn(service: VpnService) {
        probeVpn.compareAndSet(service, null)
    }

    fun protectProbeSocket(fd: Int): Boolean = probeVpn.get()?.protect(fd) ?: true

    fun isPhysicalNetworkAvailable(network: Network): Boolean {
        val connectivity = appContext.getSystemService(ConnectivityManager::class.java)
        val capabilities = connectivity?.getNetworkCapabilities(network) ?: return false
        return capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) &&
            capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)
    }

    fun findBestPhysicalNetwork(): Network? {
        val cm = appContext.getSystemService(ConnectivityManager::class.java) ?: return null
        val active = cm.activeNetwork
        val activeCaps = active?.let { cm.getNetworkCapabilities(it) }
        if (active != null && activeCaps != null &&
            activeCaps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) &&
            activeCaps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)
        ) {
            return active
        }

        val candidates = cm.allNetworks.filter { net ->
            val caps = cm.getNetworkCapabilities(net)
            caps != null &&
                caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) &&
                caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)
        }
        return candidates.firstOrNull { net ->
            cm.getNetworkCapabilities(net)?.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED) == true
        } ?: candidates.firstOrNull()
    }

    fun resolveInterfaceIndex(ifName: String, fallbackIndex: Int = 1): Int {
        if (ifName.isBlank()) return -1
        runCatching { java.net.NetworkInterface.getByName(ifName)?.index }
            .getOrNull()
            ?.takeIf { it > 0 }
            ?.let { return it }

        runCatching {
            val sysFile = File("/sys/class/net/$ifName/ifindex")
            if (sysFile.canRead()) sysFile.readText().trim().toIntOrNull() else null
        }.getOrNull()?.takeIf { it > 0 }?.let { return it }

        runCatching {
            val all = java.net.NetworkInterface.getNetworkInterfaces()
            while (all != null && all.hasMoreElements()) {
                val nif = all.nextElement()
                if (nif.name == ifName && nif.index > 0) return nif.index
            }
        }

        // Stable positive synthetic index matching getInterfaces() so sing-box NEVER receives -1
        // (which means "offline/no default interface") when Android 11-16 SELinux hides getifaddrs.
        return fallbackIndex.coerceAtLeast(1)
    }

    fun computeInterfaceFlags(javaIf: java.net.NetworkInterface?): Int {
        if (javaIf == null) return GO_FLAG_UP or GO_FLAG_RUNNING or GO_FLAG_BROADCAST or GO_FLAG_MULTICAST
        var flags = 0
        if (runCatching { javaIf.isUp }.getOrDefault(true)) {
            flags = flags or GO_FLAG_UP or GO_FLAG_RUNNING
        }
        if (runCatching { javaIf.isLoopback }.getOrDefault(false)) {
            flags = flags or GO_FLAG_LOOPBACK
        }
        if (runCatching { javaIf.isPointToPoint }.getOrDefault(false)) {
            flags = flags or GO_FLAG_POINT_TO_POINT
        }
        if (runCatching { javaIf.supportsMulticast() }.getOrDefault(true)) {
            flags = flags or GO_FLAG_MULTICAST or GO_FLAG_BROADCAST
        }
        return flags
    }

    fun createLocalDnsTransport(networkProvider: () -> Network?): LocalDNSTransport {
        return object : LocalDNSTransport {
            override fun raw(): Boolean = false

            override fun exchange(ctx: ExchangeContext, message: ByteArray) {
                ctx.errorCode(2)
            }

            override fun lookup(ctx: ExchangeContext, network: String, domain: String) {
                val net = networkProvider() ?: findBestPhysicalNetwork()
                // libbox reads ExchangeContext immediately when lookup returns. Complete it on
                // this call, never in a late callback after the native context has been released.
                val lookup = dnsExecutor.submit<List<InetAddress>> {
                    (net?.getAllByName(domain) ?: InetAddress.getAllByName(domain)).toList()
                }
                ctx.onCancel { lookup.cancel(true) }
                val addresses = try {
                    lookup.get(6, java.util.concurrent.TimeUnit.SECONDS)
                } catch (e: Exception) {
                    lookup.cancel(true)
                    if (e is InterruptedException) Thread.currentThread().interrupt()
                    ctx.errorCode(if (e.cause is java.net.UnknownHostException) 3 else 2)
                    return
                }
                val family = addresses.filter { address ->
                    when {
                        network.endsWith("4") -> address is Inet4Address
                        network.endsWith("6") -> address is Inet6Address
                        else -> true
                    }
                }
                // A valid hostname with no records for this family is NODATA, not NXDOMAIN.
                ctx.success(family.mapNotNull { it.hostAddress?.substringBefore('%') }.joinToString("\n"))
            }
        }
    }

    private fun loadAndroidSystemCaCertificates(): List<String> {
        val result = ArrayList<String>(160)
        runCatching {
            val keyStore = KeyStore.getInstance("AndroidCAStore")
            keyStore.load(null)
            val aliases = keyStore.aliases()
            while (aliases.hasMoreElements()) {
                val alias = aliases.nextElement()
                val cert = keyStore.getCertificate(alias) as? X509Certificate ?: continue
                val der = cert.encoded ?: continue
                val base64 = Base64.encodeToString(der, Base64.NO_WRAP)
                val pem = buildString(base64.length + 64) {
                    append("-----BEGIN CERTIFICATE-----\n")
                    var i = 0
                    while (i < base64.length) {
                        val end = minOf(i + 64, base64.length)
                        append(base64, i, end)
                        append('\n')
                        i = end
                    }
                    append("-----END CERTIFICATE-----")
                }
                result.add(pem)
            }
        }
        return result
    }

    class ListStringIterator(private val items: List<String>) : StringIterator {
        private var idx = 0
        override fun hasNext(): Boolean = idx < items.size
        override fun len(): Int = items.size
        override fun next(): String = items[idx++]
    }

    class ListNetworkInterfaceIterator(
        private val items: List<NetworkInterface>
    ) : NetworkInterfaceIterator {
        private var idx = 0
        override fun hasNext(): Boolean = idx < items.size
        override fun next(): NetworkInterface = items[idx++]
    }
}
