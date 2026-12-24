package com.example.data.repository

import com.example.BuildConfig
import com.example.domain.parser.subscriptionNoticesForDisplay
import com.example.data.local.dao.MetricBatchEntry
import com.example.data.local.dao.V2RayDao
import com.example.data.local.entity.SubscriptionEntity
import com.example.data.local.entity.SubscriptionTraffic
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.TargetService
import com.example.data.model.V2RayProtocol
import com.example.domain.parser.V2RayUriParser
import java.io.ByteArrayOutputStream
import javax.inject.Inject
import javax.inject.Singleton
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.withContext
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import kotlinx.coroutines.flow.first
import okhttp3.OkHttpClient
import com.example.domain.ping.readProbe
import okhttp3.Request

data class ImportSummary(
    val addedConfigs: List<V2RayConfigEntity>,
    val duplicateCount: Int,
    val invalidCount: Int,
    val importedSubscriptionCount: Int = 0,
    val failedSubscriptionCount: Int = 0
)

@Singleton
class ConfigRepository @Inject constructor(
    private val dao: V2RayDao,
    private val parser: V2RayUriParser,
    private val okHttpClient: OkHttpClient,
    private val qualityReporter: SubscriptionQualityReporter
) {
    companion object {
        private const val MAX_SUBSCRIPTION_BYTES = 8 * 1024 * 1024 // 8 MB limit for 2,000+ config subs
        private val SUBSCRIPTION_CLIENT = "v2Plus/${BuildConfig.VERSION_NAME}"
        private val SUBSCRIPTION_USER_AGENTS = listOf(
            "v2rayNG/1.9.5",
            "v2rayN/6.45",
            "Hiddify/2.5.7"
        )
    }

    fun observeExists(id: Long) = dao.observeExists(id)

    suspend fun beginQualityRun(configs: List<V2RayConfigEntity>): QualityRun? {
        val trusted = dao.observeAllSubscriptions().first()
            .filter { it.url.toHttpUrlOrNull()?.let(::trustedFeed) == true }
            .mapTo(hashSetOf()) { it.id }
        return qualityReporter.beginRun(configs.filter { it.subscriptionId in trusted })
    }

    val allConfigs: Flow<List<V2RayConfigEntity>> = dao.observeAllConfigs()
    val allSubscriptions: Flow<List<SubscriptionEntity>> = dao.observeAllSubscriptions()

    suspend fun getConfigById(id: Long): V2RayConfigEntity? = dao.getConfigById(id)

    suspend fun getAllConfigsOnce(): List<V2RayConfigEntity> = dao.getAllConfigsOnce()

    suspend fun getConfigsBySubscriptionOnce(subscriptionId: Long): List<V2RayConfigEntity> =
        dao.getConfigsBySubscriptionIdOnce(subscriptionId)

    suspend fun getManualConfigsOnce(): List<V2RayConfigEntity> = dao.getManualConfigsOnce()

    /**
     * Smart auto-detect import running completely off the Main thread:
     * distinguishes direct V2Ray URIs (vless/vmess/trojan/ss/Base64) from HTTP/HTTPS Subscription URLs
     * (Marzban, 3x-ui, Hiddify, V2Board, etc.) and commits in chunked transactions.
     */
    suspend fun smartImport(rawText: String): ImportSummary = withContext(Dispatchers.IO) {
        val analysis = parser.analyzeSmartInput(rawText)
        val allAdded = ArrayList<V2RayConfigEntity>()
        var duplicates = 0
        var invalid = analysis.invalidCount
        var subSuccess = 0
        var subFailed = 0

        if (analysis.directConfigs.isNotEmpty()) {
            val insertedIds = dao.insertConfigsChunked(analysis.directConfigs)
            insertedIds.forEachIndexed { idx, rowId ->
                if (rowId == -1L) {
                    duplicates++
                } else {
                    allAdded.add(analysis.directConfigs[idx].copy(id = rowId))
                }
            }
        }

        if (analysis.subscriptionUrls.isNotEmpty()) {
            val subResults = coroutineScope {
                analysis.subscriptionUrls.map { subUrl ->
                    async { fetchAndImportSubscription(name = "", rawUrl = subUrl) }
                }.awaitAll()
            }
            for (subResult in subResults) {
                subResult.onSuccess { subSummary ->
                    subSuccess++
                    allAdded.addAll(subSummary.addedConfigs)
                    duplicates += subSummary.duplicateCount
                    invalid += subSummary.invalidCount
                }.onFailure {
                    subFailed++
                }
            }
        }

        ImportSummary(
            addedConfigs = allAdded,
            duplicateCount = duplicates,
            invalidCount = invalid,
            importedSubscriptionCount = subSuccess,
            failedSubscriptionCount = subFailed
        )
    }

    suspend fun importFromRawText(rawText: String, subscriptionId: Long? = null): ImportSummary =
        withContext(Dispatchers.IO) {
            val batch = parser.parseBulkText(rawText, subscriptionId)
            if (batch.parsed.isEmpty()) {
                return@withContext ImportSummary(emptyList(), 0, batch.invalidCount)
            }

            val insertedIds = dao.insertConfigsChunked(batch.parsed)
            val addedConfigs = ArrayList<V2RayConfigEntity>(batch.parsed.size)
            var duplicates = 0

            insertedIds.forEachIndexed { index, rowId ->
                if (rowId == -1L) {
                    duplicates++
                } else {
                    addedConfigs.add(batch.parsed[index].copy(id = rowId))
                }
            }

            ImportSummary(
                addedConfigs = addedConfigs,
                duplicateCount = duplicates,
                invalidCount = batch.invalidCount
            )
        }

    /**
     * Explicit opt-in preview loader so users testing inside the Streaming Emulator (without host
     * clipboard paste) can immediately explore grouped subscriptions, live Real Delay probes,
     * auto-sorting, and VPN connection flows against real public TLS endpoints.
     */
    suspend fun loadPreviewTestSuite(): List<V2RayConfigEntity> = withContext(Dispatchers.IO) {
        val sub1Url = "https://preview.noraray.local/sub/europe-edge"
        val sub2Url = "https://preview.noraray.local/sub/global-cdn"

        val existing1 = dao.getSubscriptionByUrl(sub1Url)
        val sub1Id = dao.upsertSubscription(
            SubscriptionEntity(
                id = existing1?.id ?: 0L,
                name = "Europe Edge (Preview)",
                url = sub1Url,
                configCount = 3,
                lastUpdatedAt = System.currentTimeMillis()
            )
        )

        val existing2 = dao.getSubscriptionByUrl(sub2Url)
        val sub2Id = dao.upsertSubscription(
            SubscriptionEntity(
                id = existing2?.id ?: 0L,
                name = "Global CDN (Preview)",
                url = sub2Url,
                configCount = 3,
                lastUpdatedAt = System.currentTimeMillis()
            )
        )

        val sampleSpecs = listOf(
            parser.buildManualConfig(
                remark = "Cloudflare Edge • 1.1.1.1",
                protocol = V2RayProtocol.VLESS,
                host = "1.1.1.1",
                port = 443,
                credential = "9d8a1c2e-5f44-4b78-9d21-6c9f7e123401",
                network = "ws",
                security = "tls",
                sni = "cloudflare-dns.com",
                path = "/vless-ws"
            )?.copy(subscriptionId = sub1Id),
            parser.buildManualConfig(
                remark = "Quad9 Zurich • 9.9.9.9",
                protocol = V2RayProtocol.TROJAN,
                host = "9.9.9.9",
                port = 443,
                credential = "nr-preview-trojan-zurich",
                network = "tcp",
                security = "tls",
                sni = "dns.quad9.net",
                path = ""
            )?.copy(subscriptionId = sub1Id),
            parser.buildManualConfig(
                remark = "Frankfurt Timeout Node",
                protocol = V2RayProtocol.VLESS,
                host = "192.0.2.1",
                port = 443,
                credential = "2a4b6c8d-1111-4222-8333-444455556666",
                network = "grpc",
                security = "reality",
                sni = "www.microsoft.com",
                path = ""
            )?.copy(subscriptionId = sub1Id),
            parser.buildManualConfig(
                remark = "Google Edge • 8.8.8.8",
                protocol = V2RayProtocol.VMESS,
                host = "8.8.8.8",
                port = 443,
                credential = "7e1b2c3d-4a5b-4c6d-8e7f-901234567890",
                network = "ws",
                security = "tls",
                sni = "dns.google",
                path = "/vmess"
            )?.copy(subscriptionId = sub2Id),
            parser.buildManualConfig(
                remark = "Cloudflare Secondary • 1.0.0.1",
                protocol = V2RayProtocol.VLESS,
                host = "1.0.0.1",
                port = 443,
                credential = "3f2e1d0c-9a8b-4c7d-9e6f-543210987654",
                network = "ws",
                security = "tls",
                sni = "one.one.one.one",
                path = "/ray"
            )?.copy(subscriptionId = sub2Id),
            parser.buildManualConfig(
                remark = "Google Anycast • 8.8.4.4",
                protocol = V2RayProtocol.SHADOWSOCKS,
                host = "8.8.4.4",
                port = 443,
                credential = "chacha20-ietf-poly1305:preview-ss-key",
                network = "tcp",
                security = "tls",
                sni = "dns.google",
                path = ""
            )?.copy(subscriptionId = sub2Id),
            parser.buildManualConfig(
                remark = "Direct TLS • Quad9 Alt",
                protocol = V2RayProtocol.VLESS,
                host = "149.112.112.112",
                port = 443,
                credential = "5c6d7e8f-1234-4abc-9def-102938475600",
                network = "ws",
                security = "tls",
                sni = "dns.quad9.net",
                path = "/direct"
            )
        ).filterNotNull()

        val insertedIds = dao.insertConfigsChunked(sampleSpecs)
        val inserted = ArrayList<V2RayConfigEntity>()
        insertedIds.forEachIndexed { idx, rowId ->
            if (rowId != -1L) {
                inserted.add(sampleSpecs[idx].copy(id = rowId))
            }
        }
        if (inserted.isNotEmpty()) inserted else dao.getAllConfigsOnce()
    }

    suspend fun saveOrUpdateConfig(config: V2RayConfigEntity): V2RayConfigEntity {
        return if (config.id == 0L) {
            val newId = dao.upsertConfig(config)
            config.copy(id = newId)
        } else {
            dao.updateConfig(config)
            config
        }
    }

    suspend fun recordLiveInstability(configId: Long, loss: Int, score: Int) {
        dao.recordLiveInstability(configId, loss, score)
    }

    suspend fun saveProbe(configId: Long, measurement: com.example.domain.ping.RealDelayMeasurement) {
        updateMetricsForService(
            configId, TargetService.GENERAL, measurement.latencyMs, measurement.jitterMs,
            measurement.packetLossPct, measurement.stabilityScore, measurement.countryCode,
            measurement.isTunnel, measurement.firstResponseMs, measurement.worstMs, measurement.transferMs
        )
    }

    suspend fun updateMetricsForService(
        configId: Long,
        service: TargetService,
        latencyMs: Int,
        jitterMs: Int?,
        packetLossPct: Int?,
        stabilityScore: Int?,
        countryCode: String? = null,
        isTunnel: Boolean? = null,
        firstResponseMs: Int? = null,
        worstMs: Int? = null,
        transferMs: Int? = null
    ) {
        updateMetricsBatchForService(
            service = service,
            entries = listOf(
                MetricBatchEntry(
                    configId = configId,
                    latencyMs = latencyMs,
                    jitterMs = jitterMs,
                    packetLossPct = packetLossPct,
                    stabilityScore = stabilityScore,
                    countryCode = countryCode,
                    isTunnel = isTunnel,
                    firstResponseMs = firstResponseMs,
                    worstMs = worstMs,
                    transferMs = transferMs
                )
            )
        )
    }

    suspend fun clearMetricsForIds(ids: List<Long>) {
        if (ids.isEmpty()) return
        dao.clearGeneralMetricsChunked(ids)
    }

    suspend fun updateGeoInfo(configId: Long, countryCode: String?, isTunnel: Boolean) {
        dao.updateGeoInfo(configId, countryCode, isTunnel)
    }

    suspend fun updateMetricsBatchForService(
        service: TargetService,
        entries: List<MetricBatchEntry>
    ) {
        if (entries.isEmpty()) return
        dao.updateMetricsBatch(
            service = service,
            entries = entries,
            testedAt = System.currentTimeMillis()
        )
    }

    suspend fun setPinned(configId: Long, pinned: Boolean) {
        dao.setPinned(configId, pinned)
    }

    suspend fun deleteConfig(configId: Long) {
        dao.deleteConfigById(configId)
    }

    suspend fun deleteFailedConfigs(): Int = dao.deleteFailedConfigs()

    suspend fun fetchAndImportSubscription(name: String, rawUrl: String): Result<ImportSummary> =
        withContext(Dispatchers.IO) {
            runCatching {
                val input = rawUrl.trim().toHttpUrl()
                require(input.isHttps) { "HTTPS required" }
                val isInfoUrl = input.pathSegments.lastOrNull { it.isNotEmpty() } == "info"
                val feed = if (isInfoUrl) {
                    input.newBuilder().encodedPath(input.encodedPath.trimEnd('/').removeSuffix("/info"))
                        .fragment(null).build()
                } else input.newBuilder().fragment(null).build()
                val trimmedUrl = feed.toString()
                if (trimmedUrl.startsWith("https://preview.noraray.local/", ignoreCase = true)) {
                    val existingSub = dao.getSubscriptionByUrl(trimmedUrl)
                    if (existingSub != null) {
                        val existingConfigs = dao.getConfigsBySubscriptionIdOnce(existingSub.id)
                        dao.upsertSubscription(
                            existingSub.copy(
                                configCount = existingConfigs.size,
                                lastUpdatedAt = System.currentTimeMillis()
                            )
                        )
                        return@runCatching ImportSummary(
                            addedConfigs = existingConfigs,
                            duplicateCount = 0,
                            invalidCount = 0,
                            importedSubscriptionCount = 1
                        )
                    }
                }

                val replies = coroutineScope {
                    SUBSCRIPTION_USER_AGENTS.map { agent ->
                        async { fetchSubscriptionBody(Request.Builder().url(feed).header("User-Agent", agent)) }
                    }.awaitAll().filterNotNull()
                }
                val feeds = replies.mapNotNull { (title, body) ->
                    parser.parseBulkText(body).takeIf { it.parsed.isNotEmpty() }?.let { title to it }
                }
                val infoUrl = feed.newBuilder().encodedPath(feed.encodedPath.trimEnd('/') + "/info").build()
                val isAstra = replies.any { it.isAstra }
                val browserReply = if (isInfoUrl || isAstra || feeds.any { it.second.notices.isNotEmpty() }) {
                    val rawFeed = feed.newBuilder().setQueryParameter("raw", "1").build()
                    fetchSubscriptionBody(
                        Request.Builder().url(rawFeed).header("User-Agent", "Mozilla/5.0")
                            .header("X-Astra-Sub", "copy")
                            .header("Referer", infoUrl.toString())
                    )
                } else null
                val browserFeed = browserReply?.let { (title, body) ->
                    parser.parseBulkText(body).takeIf { it.parsed.isNotEmpty() }?.let { title to it }
                }
                val largestFeed = feeds.maxByOrNull { it.second.parsed.size }
                // Compare complete responses from this refresh. If a browser copy is shorter,
                // use the fuller snapshot without merging two rotating server lists.
                val primary = if (browserFeed != null &&
                    browserFeed.second.parsed.size >= (largestFeed?.second?.parsed?.size ?: 0)
                ) browserFeed else largestFeed
                val (headerTitle, parsedBatch) = primary
                    ?: error("No valid V2Ray configs found in subscription")
                val traffic = browserReply?.traffic ?: replies.firstNotNullOfOrNull { it.traffic }
                val configs = parsedBatch.parsed.toMutableList()
                if (browserFeed == null) {
                    val routes = configs.mapTo(HashSet()) { it.rawUri.substringBefore('#') }
                    for ((_, alternate) in feeds) {
                        configs.addAll(alternate.parsed.filter { routes.add(it.rawUri.substringBefore('#')) })
                    }
                }
                val notices = subscriptionNoticesForDisplay(
                    parsedBatch.notices.ifEmpty {
                        feeds.firstOrNull { it.second.notices.isNotEmpty() }?.second?.notices.orEmpty()
                    }
                )

                val existingSub = dao.getSubscriptionByUrl(trimmedUrl)
                val resolvedName = name.trim()
                    .ifBlank { headerTitle.orEmpty() }
                    .ifBlank { existingSub?.name.orEmpty() }
                    .ifBlank { parser.inferSubscriptionNameFromUrl(trimmedUrl) }
                    .take(60)

                val addedConfigs = dao.syncSubscription(
                    trimmedUrl, resolvedName, configs, System.currentTimeMillis(),
                    notices.takeIf { it.isNotEmpty() }?.joinToString("\n"),
                    traffic
                )
                val signedReplies = (replies + listOfNotNull(browserReply)).filter { it.qualityProofs.isNotEmpty() }
                val grant = signedReplies.firstOrNull()?.qualityGrant
                val proofs = signedReplies.filter { it.qualityGrant?.scope == grant?.scope }
                    .flatMap { it.qualityProofs.entries }.associate { it.key to it.value }
                dao.getSubscriptionByUrl(trimmedUrl)?.id?.let { qualityReporter.setGrant(it, grant, proofs) }
                ImportSummary(
                    addedConfigs = addedConfigs,
                    duplicateCount = parsedBatch.duplicateCount,
                    invalidCount = parsedBatch.invalidCount,
                    importedSubscriptionCount = 1
                )
            }
        }

    suspend fun deleteSubscription(subscriptionId: Long) {
        dao.removeSubscription(subscriptionId)
        qualityReporter.setGrant(subscriptionId, null)
    }

    suspend fun loadMissingSubscriptionTraffic(sub: SubscriptionEntity) = withContext(Dispatchers.IO) {
        try {
            if (sub.url.toHttpUrlOrNull()?.isHttps != true) return@withContext
            val request = Request.Builder().url(sub.url)
                .header("User-Agent", SUBSCRIPTION_USER_AGENTS.first())
                .header("X-V2Plus-Client", SUBSCRIPTION_CLIENT)
                .header("Cache-Control", "no-cache")
                .build()
            val traffic = okHttpClient.newCall(request).readProbe { response ->
                if (response.isSuccessful) parseSubscriptionTraffic(response.header("subscription-userinfo")) else null
            } ?: return@withContext
            dao.refreshTraffic(
                sub.id, sub.url, sub.lastUpdatedAt, sub.uploadBytes, sub.downloadBytes, traffic.uploadBytes, traffic.downloadBytes, traffic.totalBytes, traffic.expireAt
            )
        } catch (_: java.io.IOException) {
            // The next opening or subscription refresh can retry unavailable traffic data.
        } catch (_: IllegalArgumentException) {
            // Legacy subscriptions can contain a URL that OkHttp cannot open.
        }
    }

    private fun parseSubscriptionTraffic(header: String?): SubscriptionTraffic? {
        val fields = header?.split(';')?.mapNotNull { item ->
            val separator = item.indexOf('=')
            if (separator <= 0) return@mapNotNull null
            val value = item.substring(separator + 1).trim().toLongOrNull() ?: return@mapNotNull null
            item.substring(0, separator).trim().lowercase(java.util.Locale.ROOT) to value
        }?.toMap() ?: return null
        val upload = fields["upload"]?.takeIf { it >= 0 } ?: return null
        val download = fields["download"]?.takeIf { it >= 0 } ?: return null
        return SubscriptionTraffic(
            upload, download, fields["total"]?.takeIf { it > 0 } ?: -1L,
            fields["expire"]?.takeIf { it > 0 } ?: 0L
        )
    }

    private data class SubscriptionBody(
        val title: String?,
        val body: String,
        val isAstra: Boolean,
        val traffic: SubscriptionTraffic?,
        val qualityGrant: QualityGrant?,
        val qualityProofs: Map<String, String>
    )

    private suspend fun fetchSubscriptionBody(request: Request.Builder): SubscriptionBody? {
        return try {
            val trusted = qualityReporter.allowed && trustedFeed(request.build().url)
            request.header("Accept", "text/plain, */*").header("Cache-Control", "no-cache")
                .header("X-V2Plus-Client", SUBSCRIPTION_CLIENT)
            if (trusted) request.header("X-V2Plus-Quality", "3")
                .header("X-V2Plus-Network", qualityReporter.network())
            val client = if (trusted) okHttpClient.newBuilder().addNetworkInterceptor { chain ->
                val next = chain.request()
                chain.proceed(if (qualityReporter.allowed && trustedFeed(next.url)) next else next.newBuilder()
                    .removeHeader("X-V2Plus-Quality").removeHeader("X-V2Plus-Network").build())
            }.build() else okHttpClient
            val call = client.newCall(request.build())
            call.readProbe { response ->
                if (!response.isSuccessful) return@readProbe null
                val body = response.body ?: return@readProbe null
                val grant = if (trusted && trustedFeed(response.request.url)) {
                    QualityGrant.parse(response.header("x-astra-quality-url"), response.header("x-astra-quality-grant"))
                } else null
                val raw = readBoundedUtf8(body.byteStream(), MAX_SUBSCRIPTION_BYTES)
                val feed = if (grant == null) QualityFeed(raw, emptyMap()) else readQualityFeed(raw)
                SubscriptionBody(
                    parser.decodeHeaderTitle(response.header("profile-title")),
                    feed.body,
                    response.header("X-Astra-Share-Count") != null,
                    parseSubscriptionTraffic(response.header("subscription-userinfo")),
                    grant,
                    feed.proofs
                )
            }
        } catch (_: java.io.IOException) {
            null
        }
    }

    private fun readBoundedUtf8(input: java.io.InputStream, maxBytes: Int): String {
        val output = ByteArrayOutputStream(16 * 1024)
        val buffer = ByteArray(16 * 1024)
        var remaining = maxBytes
        while (remaining > 0) {
            val read = input.read(buffer, 0, minOf(buffer.size, remaining))
            if (read <= 0) break
            output.write(buffer, 0, read)
            remaining -= read
        }
        require(remaining > 0 || input.read() == -1) { "Subscription exceeds size limit" }
        return output.toString(Charsets.UTF_8.name())
    }
}
