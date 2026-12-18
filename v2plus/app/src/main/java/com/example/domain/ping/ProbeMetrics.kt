package com.example.domain.ping

import com.example.data.local.entity.V2RayConfigEntity
import java.io.IOException
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlin.math.abs
import kotlin.math.roundToInt
import okhttp3.Call
import okhttp3.Callback
import okhttp3.EventListener
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response

// Keep the coroutine suspended so cancellation can close a losing HTTP call immediately.
internal suspend fun <T> Call.readProbe(read: (Response) -> T): T =
    suspendCancellableCoroutine { continuation ->
        continuation.invokeOnCancellation { cancel() }
        enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) {
                continuation.resumeWithException(e)
            }

            override fun onResponse(call: Call, response: Response) {
                try {
                    continuation.resume(response.use(read))
                } catch (e: Exception) {
                    continuation.resumeWithException(e)
                }
            }
        })
    }

internal const val TRACE_PROBE = "https://cp.cloudflare.com/cdn-cgi/trace"

/** HTTPS response latency through the proxy. The tunnel and TLS setup precede requestHeadersStart. */
internal suspend fun timedProbeNs(client: OkHttpClient, url: String): Long? {
    var start: Long? = null
    var duration: Long? = null
    val listener = object : EventListener() {
        override fun requestHeadersStart(call: Call) {
            start = System.nanoTime()
            duration = null
        }

        override fun responseHeadersEnd(call: Call, response: Response) {
            start?.let { duration = System.nanoTime() - it }
        }
    }
    val request = Request.Builder().url(url).header("Cache-Control", "no-cache, no-store").build()
    val timed = client.newBuilder().cache(null).eventListener(listener).build()
    return try {
        timed.newCall(request).readProbe { response ->
            if (response.handshake == null || response.priorResponse != null) return@readProbe null
            if (url == TRACE_PROBE) {
                if (response.code != 200) return@readProbe null
                val src = response.body?.source() ?: return@readProbe null
                src.request(2048)
                val trace = src.readUtf8(minOf(2048L, src.buffer.size))
                if (!trace.contains("ip=") || !trace.contains("loc=")) return@readProbe null
            } else if (response.code != 204) return@readProbe null
            duration?.takeIf { it > 0 }
        }
    } catch (_: IOException) {
        null
    }
}

internal fun medianMs(samples: List<Long>): Int {
    require(samples.isNotEmpty())
    val sorted = samples.sorted()
    val middle = sorted.size / 2
    return ((sorted[(sorted.size - 1) / 2] + sorted[middle].toDouble()) / 2_000_000)
        .roundToInt().coerceAtLeast(1)
}

// Null slots represent failed HTTPS requests. Keep them in order so jitter never spans a gap.
internal fun evaluateSamples(attempts: List<Long?>): RealDelayMeasurement {
    val good = attempts.filterNotNull()
    val loss = if (attempts.isEmpty()) 100 else
        (100.0 * (attempts.size - good.size) / attempts.size).roundToInt()
    if (good.size < 2 || good.size * 3 < attempts.size * 2) {
        return RealDelayMeasurement(PingEngine.PING_FAILED, null, loss, 0)
    }
    val latency = medianMs(good)
    val jitter = sampleJitterMs(attempts)
    val jitterPenalty = jitter?.let { (it * 0.30).coerceAtMost(35.0) } ?: 35.0
    val latencyPenalty = ((latency - 160).coerceAtLeast(0) / 28.0).coerceAtMost(30.0)
    val score = (100 - loss * 1.15 - jitterPenalty - latencyPenalty).roundToInt().coerceIn(5, 100)
    return RealDelayMeasurement(latency, jitter, loss, score, worstMs = (good.max() / 1e6).roundToInt().coerceAtLeast(1))
}

private fun sampleJitterMs(attempts: List<Long?>): Int? {
    val changes = attempts.zipWithNext { a, b ->
        if (a == null || b == null) null else abs(a - b)
    }.filterNotNull()
    return changes.takeIf { it.isNotEmpty() }?.let { (it.average() / 1_000_000).roundToInt() }
}

internal fun incompleteProbe(
    firstLatencyNs: Long,
    firstResponseMs: Int,
    attempts: List<Long?>
): RealDelayMeasurement {
    val successful = attempts.filterNotNull()
    // A verified initial request is still a success if the entire follow-up
    // burst times out. Include it in both sides of that loss estimate.
    val includeInitial = successful.isEmpty()
    val samples = if (includeInitial) listOf(firstLatencyNs) else successful
    val failed = attempts.count { it == null }
    val observed = attempts.size + if (includeInitial) 1 else 0
    return RealDelayMeasurement(
        latencyMs = medianMs(samples),
        jitterMs = sampleJitterMs(attempts),
        packetLossPct = (100.0 * failed / observed).roundToInt(),
        stabilityScore = 20,
        firstResponseMs = firstResponseMs,
        worstMs = (samples.max() / 1e6).roundToInt().coerceAtLeast(1)
    )
}

// A separate HTTPS origin tests a fresh tunnel and actual encrypted payload delivery.
// Limit both reads to 16 KiB, even when a server ignores Range.
internal suspend fun transferTimeMs(base: OkHttpClient, timeoutMs: Int): Int {
    val client = base.newBuilder().cache(null)
        .callTimeout(timeoutMs.toLong(), TimeUnit.MILLISECONDS)
        .build()
    val targets = listOf(
        "https://speed.cloudflare.com/__down?bytes=16384",
        "https://www.gstatic.com/webp/gallery/1.webp"
    )
    for ((index, url) in targets.withIndex()) {
        currentCoroutineContext().ensureActive()
        val request = Request.Builder().url(url)
            .header("Accept-Encoding", "identity")
            .header("Cache-Control", "no-store, no-cache")
            .apply { if (index == 1) header("Range", "bytes=0-16383") }
            .build()
        val start = System.nanoTime()
        try {
            val valid = client.newCall(request).readProbe { response ->
                if (response.handshake == null || response.priorResponse != null) return@readProbe false
                val body = response.body ?: return@readProbe false
                val type = body.contentType()?.subtype
                if (index == 0) {
                    if (response.code != 200 || type != "octet-stream") return@readProbe false
                } else if (response.code !in listOf(200, 206) || type != "webp") return@readProbe false
                val source = body.source()
                if (!source.request(16384L)) return@readProbe false
                if (index == 1) {
                    if (source.readUtf8(4) != "RIFF") return@readProbe false
                    source.skip(4)
                    if (source.readUtf8(4) != "WEBP") return@readProbe false
                }
                true
            }
            if (valid) return ((System.nanoTime() - start) / 1e6).roundToInt().coerceAtLeast(1)
        } catch (_: IOException) {
            // A filtered or rate-limited speed test host should not condemn the server.
        }
    }
    return -1
}

internal fun RealDelayMeasurement.withTransfer(firstMs: Int, payloadMs: Int): RealDelayMeasurement {
    val setupPenalty = ((firstMs - 1000).coerceAtLeast(0) / 250).coerceAtMost(12)
    val slowPenalty = ((payloadMs - 1200).coerceAtLeast(0) / 150).coerceAtMost(20)
    val spikePenalty = ((worstMs ?: latencyMs) - latencyMs).coerceIn(0, 1000) / 100
    val score = (stabilityScore - setupPenalty - slowPenalty - spikePenalty).coerceAtLeast(1)
    return copy(firstResponseMs = firstMs, transferMs = payloadMs,
        stabilityScore = if (payloadMs > 0) score else minOf(30, score))
}

internal fun connectionCost(
    latency: Int, jitter: Int?, loss: Int?, transferMs: Int? = null,
    firstResponseMs: Int? = null, worstMs: Int? = null
): Long {
    val transfer = when {
        transferMs == null -> 150
        transferMs <= 0 -> 10_000
        else -> transferMs / 20
    }
    return latency.toLong() + 2L * (jitter ?: 100) + 25L * (loss ?: 10) +
        transfer + (firstResponseMs ?: 0) / 30 + ((worstMs ?: latency) - latency).coerceAtLeast(0) / 5
}

// Subscriptions often group servers by carrier or region. Interleave contiguous groups so
// the first batch is representative, without silently discarding the tail of a large list.
internal fun orderedCandidates(configs: List<V2RayConfigEntity>, width: Int): List<V2RayConfigEntity> {
    require(width > 0)
    val (preferred, rest) = configs.partition { it.isPinned || it.isReachable }
    val sorted = preferred.sortedWith(compareBy<V2RayConfigEntity> { !it.isPinned }.thenBy {
        connectionCost(it.latencyMs?.takeIf { ms -> ms > 0 } ?: Int.MAX_VALUE,
            it.jitterMs, it.packetLossPct, it.transferMs, it.firstResponseMs, it.worstMs)
    })
    return buildList(configs.size) {
        addAll(sorted)
        for (group in listOf(rest.filter { it.latencyMs == null }, rest.filter { it.latencyMs != null })) {
            if (group.isEmpty()) continue
            val stride = (group.size + width - 1) / width
            for (offset in 0 until stride) {
                for (i in offset until group.size step stride) add(group[i])
            }
        }
    }
}


internal fun prioritizeActiveConfigs(
    connectedId: Long?,
    selectedId: Long?,
    remainingOrder: Comparator<V2RayConfigEntity>
): Comparator<V2RayConfigEntity> = compareBy<V2RayConfigEntity> { config ->
    when (config.id) {
        connectedId -> 0
        selectedId -> 1
        else -> 2
    }
}.then(remainingOrder)

internal fun pingFirstConfigOrder(
    startedAt: Long = 0L,
    targetIds: Set<Long> = emptySet()
): Comparator<V2RayConfigEntity> {
    fun pending(config: V2RayConfigEntity): Boolean =
        config.id in targetIds && (config.lastTestedAt ?: 0L) < startedAt

    return compareBy(
        { !it.isPinned },
        { when {
            pending(it) || it.latencyMs == null -> 1
            it.isReachable -> 0
            else -> 2
        } },
        { it.latencyMs?.takeIf { value -> value > 0 && !pending(it) } ?: Int.MAX_VALUE },
        { it.jitterMs?.takeIf { value -> value >= 0 && !pending(it) } ?: Int.MAX_VALUE },
        { -it.createdAt },
        { it.id }
    )
}
