package com.example.data.local.entity

import androidx.compose.runtime.Immutable
import androidx.room.Entity
import androidx.room.Index
import androidx.room.PrimaryKey
import com.example.data.model.TargetService
import com.example.data.model.V2RayProtocol

@Immutable
@Entity(
    tableName = "v2ray_configs",
    indices = [Index(value = ["rawUri", "subscriptionId"], unique = true)]
)
data class V2RayConfigEntity(
    @PrimaryKey(autoGenerate = true) val id: Long = 0L,
    val remark: String,
    val protocol: String,
    val host: String,
    val port: Int,
    val network: String = "tcp",
    val security: String = "none",
    val sni: String = "",
    val path: String = "",
    val credential: String = "",
    val rawUri: String,
    val subscriptionId: Long? = null,
    val isPinned: Boolean = false,
    // General Real Delay metrics
    val latencyMs: Int? = null,
    val jitterMs: Int? = null,
    val packetLossPct: Int? = null,
    val stabilityScore: Int? = null,
    val firstResponseMs: Int? = null,
    val worstMs: Int? = null,
    // Time to receive 16 KiB, including setup. -1 means both payload checks failed.
    val transferMs: Int? = null,
    // Dedicated per-service verified metrics (never falsely inherited from General ping!)
    val telegramLatencyMs: Int? = null,
    val telegramLossPct: Int? = null,
    val telegramScore: Int? = null,
    val instagramLatencyMs: Int? = null,
    val instagramLossPct: Int? = null,
    val instagramScore: Int? = null,
    val youtubeLatencyMs: Int? = null,
    val youtubeLossPct: Int? = null,
    val youtubeScore: Int? = null,
    val gamingLatencyMs: Int? = null,
    val gamingJitterMs: Int? = null,
    val gamingLossPct: Int? = null,
    val gamingScore: Int? = null,
    val lastTestedAt: Long? = null,
    val createdAt: Long = System.currentTimeMillis(),
    val countryCode: String? = null,
    val isTunnel: Boolean = false
) {
    val protocolEnum: V2RayProtocol
        get() = V2RayProtocol.fromString(protocol)

    val isReachable: Boolean
        get() = latencyMs != null && latencyMs > 0

    val hasZeroDrops: Boolean
        get() = isReachable && (packetLossPct == null || packetLossPct == 0)

    fun latencyForService(service: TargetService): Int? = when (service) {
        TargetService.GENERAL -> latencyMs
        TargetService.TELEGRAM -> telegramLatencyMs
        TargetService.INSTAGRAM -> instagramLatencyMs
        TargetService.YOUTUBE -> youtubeLatencyMs
        TargetService.GAMING -> gamingLatencyMs
    }

    fun lossForService(service: TargetService): Int? = when (service) {
        TargetService.GENERAL -> packetLossPct
        TargetService.TELEGRAM -> telegramLossPct
        TargetService.INSTAGRAM -> instagramLossPct
        TargetService.YOUTUBE -> youtubeLossPct
        TargetService.GAMING -> gamingLossPct
    }

    fun jitterForService(service: TargetService): Int? = when (service) {
        TargetService.GAMING -> gamingJitterMs ?: jitterMs
        else -> jitterMs
    }

    fun isReachableForService(service: TargetService): Boolean {
        val delay = latencyForService(service)
        return delay != null && delay > 0
    }

    fun hasZeroDropsForService(service: TargetService): Boolean {
        if (!isReachableForService(service)) return false
        val loss = lossForService(service)
        return loss == null || loss == 0
    }

    /**
     * Strictly uses ONLY the verified measurement for [service]:
     * - Returns 0 if not yet tested for [service]
     * - Returns -1 if the server FAILED the strict [service] verification (so it never ranks high!)
     * - Returns 1..99 if verified reachable for [service]
     */
    fun scoreForService(service: TargetService): Int {
        val delay = latencyForService(service) ?: return 0
        if (delay <= 0) return -1

        val storedScore = when (service) {
            TargetService.GENERAL -> stabilityScore
            TargetService.TELEGRAM -> telegramScore
            TargetService.INSTAGRAM -> instagramScore
            TargetService.YOUTUBE -> youtubeScore
            TargetService.GAMING -> gamingScore
        }

        val jitter = (jitterForService(service) ?: 16).coerceAtLeast(0)
        val loss = (lossForService(service) ?: 0).coerceIn(0, 100)
        val baseStability = (storedScore ?: 80).coerceIn(5, 100)
        val isTlsLike = security.equals("tls", true) || security.equals("reality", true)
        val isStreamNet = network.equals("ws", true) || network.equals("grpc", true) || network.equals("xhttp", true)
        val isLowOverheadNet = network.equals("tcp", true) ||
            network.equals("grpc", true) ||
            security.equals("reality", true)

        val rawScore = when (service) {
            TargetService.GENERAL -> {
                val delayScore = (100f - (delay / 4.8f)).coerceIn(10f, 100f)
                val jitterScore = (100f - (jitter * 0.9f)).coerceIn(15f, 100f)
                val dropPenalty = loss * 0.65f
                delayScore * 0.50f + baseStability * 0.35f + jitterScore * 0.15f - dropPenalty
            }

            TargetService.INSTAGRAM -> {
                val delayScore = (100f - (delay / 4.0f)).coerceIn(5f, 100f)
                val jitterScore = (100f - (jitter * 1.6f)).coerceIn(5f, 100f)
                val dropPenalty = loss * 1.05f
                val transportBonus = (if (isTlsLike) 4f else -4f) + (if (isStreamNet) 3f else 0f)
                delayScore * 0.36f + jitterScore * 0.34f + baseStability * 0.30f + transportBonus - dropPenalty
            }

            TargetService.TELEGRAM -> {
                val delayScore = (100f - (delay / 3.5f)).coerceIn(5f, 100f)
                val jitterScore = (100f - (jitter * 1.1f)).coerceIn(10f, 100f)
                val dropPenalty = loss * 1.25f
                val fastProtoBonus = if (protocolEnum == V2RayProtocol.VLESS || protocolEnum == V2RayProtocol.TROJAN) 4f else 0f
                delayScore * 0.42f + baseStability * 0.43f + jitterScore * 0.15f + fastProtoBonus - dropPenalty
            }

            TargetService.YOUTUBE -> {
                val delayScore = (100f - (delay / 5.2f)).coerceIn(8f, 100f)
                val jitterScore = (100f - (jitter * 2.0f)).coerceIn(5f, 100f)
                val dropPenalty = loss * 1.10f
                val streamBonus = if (network.equals("grpc", true) || network.equals("ws", true)) 5f else 0f
                jitterScore * 0.42f + baseStability * 0.40f + delayScore * 0.18f + streamBonus - dropPenalty
            }

            TargetService.GAMING -> {
                val jitterScore = (100f - (jitter * 2.5f)).coerceIn(0f, 100f)
                val delayScore = (100f - ((delay - 40).coerceAtLeast(0) / 3.8f)).coerceIn(5f, 100f)
                val dropPenalty = loss * 1.55f
                val lowOverheadBonus = (if (isLowOverheadNet) 6f else -3f) +
                    if (protocolEnum == V2RayProtocol.VLESS ||
                        protocolEnum == V2RayProtocol.TROJAN ||
                        protocolEnum == V2RayProtocol.SHADOWSOCKS
                    ) 3f else 0f
                jitterScore * 0.50f + baseStability * 0.32f + delayScore * 0.18f + lowOverheadBonus - dropPenalty
            }
        }

        return rawScore.toInt().coerceIn(1, 99)
    }
}
