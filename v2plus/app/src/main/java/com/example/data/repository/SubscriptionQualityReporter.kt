package com.example.data.repository

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.TelephonyNetworkSpecifier
import android.os.Build
import android.telephony.SubscriptionManager
import android.telephony.TelephonyManager
import android.util.Base64
import com.example.data.local.entity.V2RayConfigEntity
import com.example.domain.ping.RealDelayMeasurement
import com.example.domain.ping.readProbe
import dagger.hilt.android.qualifiers.ApplicationContext
import java.io.IOException
import java.net.Proxy
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import javax.inject.Inject
import javax.inject.Singleton
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import okhttp3.ConnectionPool
import okhttp3.Dns
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject

internal fun mobileOperator(plmn: String?, name: String?): String =
    when (plmn) {
        "43211" -> "mci"
        "43235" -> "irancell"
        "43220" -> "rightel"
        else -> when (name.orEmpty().lowercase().filterNot { it.isWhitespace() || it == '-' || it == '\u200c' }) {
            "irancell", "mtnirancell", "ایرانسل" -> "irancell"
            "mci", "irmci", "hamraheaval", "همراهاول" -> "mci"
            "rightel", "irrightel", "رایتل" -> "rightel"
            "shatel", "shatelmobile", "شاتل", "شاتلموبایل" -> "shatel"
            else -> "auto"
        }
    }

internal fun trustedFeed(url: HttpUrl) = url.isHttps && url.host == "sub.vokqem.ir" &&
    url.port == 443 && url.username.isEmpty() && url.password.isEmpty() &&
    url.encodedPath.startsWith("/sub/")

internal fun reliableRun(total: Int, usable: Int) = total > 0 && usable * 5 >= total

internal data class QualityGrant(val url: HttpUrl, val token: String) {
    companion object {
        private val tokenPattern = Regex("[0-9a-f]{32}\\.[0-9]{1,12}\\.[0-9a-f]{64}")

        fun parse(url: String?, token: String?): QualityGrant? {
            val endpoint = url?.toHttpUrlOrNull() ?: return null
            if (!endpoint.isHttps || endpoint.username.isNotEmpty() || endpoint.password.isNotEmpty() ||
                endpoint.query != null || endpoint.fragment != null ||
                !endpoint.encodedPath.endsWith("/api/v1/sub-quality")
            ) return null
            if (token == null || !tokenPattern.matches(token)) return null
            return QualityGrant(endpoint, token)
        }
    }

    val scope: String get() = token.substringBefore('.')

    val expiresAtSeconds: Long
        get() = token.substringAfter('.').substringBefore('.').toLong()
}

internal data class QualityFeed(val body: String, val proofs: Map<String, String>)

private val proofSuffix = Regex("~astra-q2\\.([A-Za-z0-9_-]{1,768}\\.[a-f0-9]{32})$")

private fun qualityRouteKey(link: String): String {
    val digest = MessageDigest.getInstance("SHA-256").digest(link.substringBefore('#').toByteArray())
    return Base64.encodeToString(digest, Base64.NO_WRAP or Base64.URL_SAFE or Base64.NO_PADDING)
}

internal fun readQualityFeed(body: String): QualityFeed {
    val plain = try {
        Base64.decode(body, Base64.DEFAULT).toString(Charsets.UTF_8)
    } catch (_: IllegalArgumentException) {
        return QualityFeed(body, emptyMap())
    }
    val proofs = mutableMapOf<String, String>()
    val cleaned = plain.lineSequence().joinToString("\n") { line ->
        val marker = proofSuffix.find(line) ?: return@joinToString line
        val link = line.substring(0, marker.range.first).removeSuffix("#")
        proofs[qualityRouteKey(link)] = marker.groupValues[1]
        link
    }
    return if (proofs.isEmpty()) QualityFeed(body, emptyMap()) else QualityFeed(cleaned, proofs)
}

@Singleton
class SubscriptionQualityReporter @Inject constructor(
    @ApplicationContext context: Context,
    client: OkHttpClient
) {
    private val prefs = context.getSharedPreferences("astra_subscription_quality", Context.MODE_PRIVATE)
    private val consentKey = "quality_explicit_consent_v1"
    val decided get() = prefs.contains(consentKey)
    val allowed get() = prefs.getBoolean(consentKey, false)
    @Volatile private var generation = 0L
    private val active = mutableSetOf<okhttp3.Call>()

    init {
        // A pre-upgrade preference or identifier is not informed consent.
        if (!decided) prefs.edit().clear().apply()
    }

    @Synchronized fun setConsent(enable: Boolean) {
        if (decided && enable == allowed) return
        generation++
        active.forEach { it.cancel() }
        proofsBySubscription.clear()
        val editor = prefs.edit().clear().putBoolean(consentKey, enable)
        if (enable) editor.putString("device", UUID.randomUUID().toString().replace("-", ""))
        editor.apply()
    }

    private val http = client.newBuilder()
        .callTimeout(8, TimeUnit.SECONDS)
        .followRedirects(false)
        .followSslRedirects(false)
        .build()
    private val appContext = context

    private val connectivity get() = appContext.getSystemService(ConnectivityManager::class.java)

    fun network(): String {
        if (!allowed) return "other"
        return networkOperator(connectivity?.activeNetwork)
    }

    private fun networkOperator(network: Network?): String {
        if (network == null) return "other"
        val caps = connectivity?.getNetworkCapabilities(network) ?: return "other"
        if (!caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN) ||
            caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
        ) return "vpn"
        if (!caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)) return "auto"
        return runCatching {
            val phone = appContext.getSystemService(TelephonyManager::class.java) ?: return "auto"
            val dataPhone = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                val subId = (caps.networkSpecifier as? TelephonyNetworkSpecifier)?.subscriptionId
                    ?: return "auto"
                if (SubscriptionManager.isValidSubscriptionId(subId)) phone.createForSubscriptionId(subId)
                else return "auto"
            } else return "auto"
            mobileOperator(dataPhone.networkOperator, dataPhone.networkOperatorName)
        }.getOrDefault("auto")
    }
    private val proofsBySubscription = ConcurrentHashMap<Long, Map<String, String>>()
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    private data class Sample(
        val subscriptionId: Long,
        val operator: String,
        val physicalNetwork: Network?,
        val routeKey: String,
        val proof: String,
        val ping: Int,
        val jitter: Int?,
        val loss: Int,
        val usable: Boolean
    )

    @Synchronized internal fun setGrant(id: Long, grant: QualityGrant?, proofs: Map<String, String> = emptyMap()) {
        prefs.edit().apply {
            if (!allowed || grant == null || proofs.isEmpty()) {
                remove("url:$id")
                remove("grant:$id")
                remove("proofs:$id")
                proofsBySubscription.remove(id)
            } else {
                putString("url:$id", grant.url.toString())
                putString("grant:$id", grant.token)
                putString("proofs:$id", JSONObject(proofs).toString())
                proofsBySubscription[id] = proofs
            }
        }.apply()
    }

    @Synchronized private fun readGrant(id: Long): QualityGrant? =
        QualityGrant.parse(prefs.getString("url:$id", null), prefs.getString("grant:$id", null))

    @Synchronized private fun proofFor(config: V2RayConfigEntity): String? {
        if (!allowed) return null
        val id = config.subscriptionId ?: return null
        if (!prefs.contains("proofs:$id")) return null
        val proofs = proofsBySubscription.computeIfAbsent(id) {
            val encoded = prefs.getString("proofs:$id", null) ?: return@computeIfAbsent emptyMap()
            runCatching {
                val json = JSONObject(encoded)
                json.keys().asSequence().associateWith { key -> json.getString(key) }
            }.getOrDefault(emptyMap())
        }
        val routeKey = qualityRouteKey(config.rawUri)
        return proofs[routeKey]
    }

    private fun sample(config: V2RayConfigEntity, proof: String, result: RealDelayMeasurement) =
        Sample(requireNotNull(config.subscriptionId), networkOperator(result.physicalNetwork),
            result.physicalNetwork, qualityRouteKey(config.rawUri), proof,
            result.latencyMs.takeIf { it in 1..60_000 } ?: -1,
            result.jitterMs?.takeIf { it in 0..60_000 }, result.packetLossPct.coerceIn(0, 100),
            result.latencyMs in 1..60_000 && result.packetLossPct in 0..49 && (result.transferMs ?: 0) > 0)

    private data class RunSummary(
        val id: String,
        val selected: Int,
        val eligible: Int,
        val measured: Int,
    )

    fun beginRun(configs: List<V2RayConfigEntity>): QualityRun? {
        val epoch = generation
        if (!allowed) return null
        val device = prefs.getString("device", null) ?: return null
        val proofs = configs.mapNotNull { config -> proofFor(config)?.let { config.id to (config to it) } }.toMap()
        if (proofs.isEmpty()) return null
        val grants = proofs.values.mapNotNull { it.first.subscriptionId }.distinct()
            .associateWith { readGrant(it) }
        val pending = ConcurrentHashMap<Long, Sample>()
        val finished = java.util.concurrent.atomic.AtomicBoolean()
        return QualityRun(
            record = { configId, result ->
                if (allowed && generation == epoch) proofs[configId]?.let { (config, proof) ->
                    pending.putIfAbsent(configId, sample(config, proof, result))
                }
            },
            finish = {
                if (finished.compareAndSet(false, true) && pending.size == proofs.size) {
                    scope.launch {
                        val all = pending.values.distinctBy { it.subscriptionId to it.routeKey }
                        if (!reliableRun(all.size, all.count { it.usable })) return@launch
                        if (all.any { it.physicalNetwork != all.first().physicalNetwork ||
                                it.operator != all.first().operator }) return@launch
                        for ((id, rows) in all.groupBy { it.subscriptionId }) {
                            val grant = grants[id] ?: continue
                            if (!reliableRun(rows.size, rows.count { it.usable })) continue
                            val meta = RunSummary(UUID.randomUUID().toString(), rows.size, rows.size, rows.size)
                            for ((index, batch) in rows.chunked(100).withIndex()) {
                                if (index > 0) delay(2200)
                                upload(grant, batch, meta, device, epoch)
                            }
                        }
                    }
                }
            },
        )
    }

    private suspend fun upload(grant: QualityGrant, samples: List<Sample>, run: RunSummary, device: String, epoch: Long) {
        val network = samples.firstOrNull()?.physicalNetwork
        val sender = if (network == null) http else http.newBuilder()
            .socketFactory(network.socketFactory)
            .proxy(Proxy.NO_PROXY)
            .dns(object : Dns {
                override fun lookup(hostname: String) = network.getAllByName(hostname).toList()
            })
            .connectionPool(ConnectionPool(0, 1, TimeUnit.SECONDS))
            .build()
        val batchId = UUID.randomUUID().toString()
        repeat(5) { attempt ->
            val seconds = System.currentTimeMillis() / 1000
            if (!allowed || generation != epoch || grant.expiresAtSeconds <= seconds) return
            if (network != null && connectivity?.getNetworkCapabilities(network) == null) return
            val id = samples.first().subscriptionId
            if (readGrant(id) != grant || samples.any {
                    proofsBySubscription[id]?.get(it.routeKey) != it.proof
                }) return
            val metrics = JSONArray()
            samples.forEach {
                metrics.put(JSONObject().put("operator", it.operator).put("proof", it.proof).put("ping_ms", it.ping)
                    .put("jitter_ms", it.jitter ?: JSONObject.NULL).put("loss_pct", it.loss))
            }
            val json = JSONObject().put("device", device).put("samples", metrics).put("batch_id", batchId)
            json.put("run_id", run.id).put("selected", run.selected)
                .put("eligible", run.eligible).put("measured", run.measured)
            val request = Request.Builder().url(grant.url)
                .header("Authorization", "Bearer ${grant.token}")
                .post(json.toString().toRequestBody("application/json".toMediaType()))
                .build()
            val call = synchronized(this) {
                if (!allowed || generation != epoch) return
                sender.newCall(request).also { active.add(it) }
            }
            val retry = try {
                call.readProbe { it.code == 429 || it.code >= 500 }
            } catch (_: IOException) {
                true
            } finally {
                synchronized(this) { active.remove(call) }
            }
            if (!retry || generation != epoch) return
            if (attempt < 4) delay((attempt + 1) * 2_500L)
        }
    }
}

class QualityRun internal constructor(
    val record: (Long, RealDelayMeasurement) -> Unit,
    val finish: () -> Unit,
)
