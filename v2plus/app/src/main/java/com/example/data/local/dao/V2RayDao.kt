package com.example.data.local.dao

import androidx.room.Dao
import androidx.room.Insert
import androidx.room.OnConflictStrategy
import androidx.room.Query
import androidx.room.Transaction
import androidx.room.Update
import com.example.data.local.entity.SubscriptionEntity
import com.example.data.local.entity.SubscriptionTraffic
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.TargetService
import kotlinx.coroutines.flow.Flow

data class MetricBatchEntry(
    val configId: Long,
    val latencyMs: Int,
    val jitterMs: Int?,
    val packetLossPct: Int?,
    val stabilityScore: Int?,
    val countryCode: String? = null,
    val isTunnel: Boolean? = null,
    val firstResponseMs: Int? = null,
    val worstMs: Int? = null,
    val transferMs: Int? = null
)

@Dao
interface V2RayDao {
    @Query("SELECT * FROM v2ray_configs ORDER BY createdAt DESC")
    fun observeAllConfigs(): Flow<List<V2RayConfigEntity>>

    @Query("SELECT EXISTS(SELECT 1 FROM v2ray_configs WHERE id = :id)")
    fun observeExists(id: Long): Flow<Boolean>

    @Transaction
    suspend fun removeSubscription(id: Long) {
        deleteConfigsBySubscriptionId(id)
        deleteSubscriptionById(id)
    }

    @Query("SELECT * FROM v2ray_configs WHERE id = :id LIMIT 1")
    suspend fun getConfigById(id: Long): V2RayConfigEntity?

    @Query("SELECT * FROM v2ray_configs ORDER BY createdAt DESC")
    suspend fun getAllConfigsOnce(): List<V2RayConfigEntity>

    @Query("SELECT * FROM v2ray_configs WHERE subscriptionId = :subscriptionId ORDER BY createdAt DESC")
    suspend fun getConfigsBySubscriptionIdOnce(subscriptionId: Long): List<V2RayConfigEntity>

    @Query("SELECT * FROM v2ray_configs WHERE subscriptionId IS NULL ORDER BY createdAt DESC")
    suspend fun getManualConfigsOnce(): List<V2RayConfigEntity>

    @Insert(onConflict = OnConflictStrategy.IGNORE)
    suspend fun insertConfigs(configs: List<V2RayConfigEntity>): List<Long>

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun upsertConfig(config: V2RayConfigEntity): Long

    @Update
    suspend fun updateConfig(config: V2RayConfigEntity)

    @Query("SELECT rawUri FROM v2ray_configs WHERE subscriptionId IS NULL AND rawUri IN (:uris)")
    suspend fun existingManualUris(uris: List<String>): List<String>

    @Transaction
    suspend fun insertConfigsChunked(configs: List<V2RayConfigEntity>): List<Long> {
        val result = ArrayList<Long>(configs.size)
        configs.chunked(400).forEach { chunk ->
            // SQLite treats NULLs as distinct in unique indices, so handle manual links explicitly.
            val manual = chunk.filter { it.subscriptionId == null }.map { it.rawUri }
            if (manual.isEmpty()) {
                result.addAll(insertConfigs(chunk))
            } else {
                val seen = existingManualUris(manual).toMutableSet()
                val keep = chunk.map { it.subscriptionId != null || seen.add(it.rawUri) }
                val inserted = insertConfigs(chunk.filterIndexed { i, _ -> keep[i] }).iterator()
                keep.forEach { result.add(if (it) inserted.next() else -1L) }
            }
        }
        return result
    }

    @Query("DELETE FROM v2ray_configs WHERE subscriptionId = :subId AND id IN (:ids)")
    suspend fun deleteStaleConfigs(subId: Long, ids: List<Long>)

    /** Commit metadata and servers together. Keep IDs, pins and measurements for unchanged links. */
    @Transaction
    suspend fun syncSubscription(
        url: String, name: String, configs: List<V2RayConfigEntity>, updatedAt: Long,
        panelNotices: String? = null,
        traffic: SubscriptionTraffic? = null
    ): List<V2RayConfigEntity> {
        require(configs.isNotEmpty())
        val old = getSubscriptionByUrl(url)
        val sub = (old ?: SubscriptionEntity(name = name, url = url)).copy(
            name = name, configCount = configs.size, lastUpdatedAt = updatedAt, panelNotices = panelNotices,
            uploadBytes = traffic?.uploadBytes ?: old?.uploadBytes ?: 0L,
            downloadBytes = traffic?.downloadBytes ?: old?.downloadBytes ?: 0L,
            totalBytes = traffic?.totalBytes ?: old?.totalBytes ?: 0L,
            expireAt = traffic?.expireAt ?: old?.expireAt ?: 0L
        )
        val subId = upsertSubscription(sub)
        val previous = getConfigsBySubscriptionIdOnce(subId).associateBy { it.rawUri }.toMutableMap()
        // Preserve selection when a provider only changes the display text after '#'.
        val exact = configs.mapNotNull { previous.remove(it.rawUri) }.associateBy { it.rawUri }
        val renamed = previous.values.groupBy { it.rawUri.substringBefore('#') }
        val incoming = configs.map { item ->
            val saved = exact[item.rawUri]
            if (saved != null) return@map saved
            val oldName = renamed[item.rawUri.substringBefore('#')]?.singleOrNull()
            if (oldName != null && previous.remove(oldName.rawUri) != null) {
                val changed = oldName.copy(rawUri = item.rawUri, remark = item.remark)
                updateConfig(changed)
                changed
            } else item.copy(id = 0, subscriptionId = subId)
        }
        previous.values.map { it.id }.chunked(400).forEach { deleteStaleConfigs(subId, it) }
        val added = insertConfigsChunked(incoming.filter { it.id == 0L }).iterator()
        return incoming.map { item ->
            if (item.id != 0L) item else {
                val newId = added.next()
                check(newId > 0) { "Subscription contains conflicting entries" }
                item.copy(id = newId)
            }
        }
    }

    @Query("""
        UPDATE subscriptions
        SET uploadBytes = :upload, downloadBytes = :download, totalBytes = :total, expireAt = :expire
        WHERE id = :id AND url = :url AND lastUpdatedAt = :revision AND uploadBytes = :oldUpload AND downloadBytes = :oldDownload
    """)
    suspend fun refreshTraffic(id: Long, url: String, revision: Long, oldUpload: Long, oldDownload: Long, upload: Long, download: Long, total: Long, expire: Long)

    /**
     * Single-transaction batch metric commit: prevents 2,000 separate Room Flow emissions during ping tests!
     */
    @Transaction
    suspend fun updateMetricsBatch(
        service: TargetService,
        entries: List<MetricBatchEntry>,
        testedAt: Long
    ) {
        for (item in entries) {
            when (service) {
                TargetService.GENERAL -> updateGeneralMetrics(
                    id = item.configId,
                    latencyMs = item.latencyMs,
                    jitterMs = item.jitterMs,
                    packetLossPct = item.packetLossPct,
                    stabilityScore = item.stabilityScore,
                    countryCode = item.countryCode,
                    isTunnel = item.isTunnel,
                    firstResponseMs = item.firstResponseMs,
                    worstMs = item.worstMs,
                    transferMs = item.transferMs,
                    testedAt = testedAt
                )

                TargetService.TELEGRAM -> updateTelegramMetrics(
                    id = item.configId,
                    latencyMs = item.latencyMs,
                    jitterMs = item.jitterMs,
                    packetLossPct = item.packetLossPct,
                    stabilityScore = item.stabilityScore,
                    testedAt = testedAt
                )

                TargetService.INSTAGRAM -> updateInstagramMetrics(
                    id = item.configId,
                    latencyMs = item.latencyMs,
                    jitterMs = item.jitterMs,
                    packetLossPct = item.packetLossPct,
                    stabilityScore = item.stabilityScore,
                    testedAt = testedAt
                )

                TargetService.YOUTUBE -> updateYoutubeMetrics(
                    id = item.configId,
                    latencyMs = item.latencyMs,
                    jitterMs = item.jitterMs,
                    packetLossPct = item.packetLossPct,
                    stabilityScore = item.stabilityScore,
                    testedAt = testedAt
                )

                TargetService.GAMING -> updateGamingMetrics(
                    id = item.configId,
                    latencyMs = item.latencyMs,
                    jitterMs = item.jitterMs,
                    packetLossPct = item.packetLossPct,
                    stabilityScore = item.stabilityScore,
                    testedAt = testedAt
                )
            }
        }
    }

    @Query(
        """
        UPDATE v2ray_configs
        SET latencyMs = :latencyMs,
            jitterMs = :jitterMs,
            packetLossPct = :packetLossPct,
            stabilityScore = :stabilityScore,
            firstResponseMs = :firstResponseMs,
            worstMs = :worstMs,
            transferMs = :transferMs,
            countryCode = COALESCE(:countryCode, countryCode),
            isTunnel = COALESCE(:isTunnel, isTunnel),
            lastTestedAt = :testedAt
        WHERE id = :id
        """
    )
    suspend fun updateGeneralMetrics(
        id: Long,
        latencyMs: Int,
        jitterMs: Int?,
        packetLossPct: Int?,
        stabilityScore: Int?,
        countryCode: String?,
        isTunnel: Boolean?,
        firstResponseMs: Int?,
        worstMs: Int?,
        transferMs: Int?,
        testedAt: Long
    )

    @Transaction
    suspend fun clearGeneralMetricsChunked(ids: List<Long>) {
        if (ids.isEmpty()) return
        ids.chunked(400).forEach { chunk ->
            clearGeneralMetricsByIds(chunk)
        }
    }

    @Query(
        """
        UPDATE v2ray_configs
        SET latencyMs = NULL,
            jitterMs = NULL,
            packetLossPct = NULL,
            firstResponseMs = NULL,
            worstMs = NULL,
            transferMs = NULL,
            stabilityScore = NULL
        WHERE id IN (:ids)
        """
    )
    suspend fun clearGeneralMetricsByIds(ids: List<Long>)

    @Query(
        """
        UPDATE v2ray_configs
        SET countryCode = COALESCE(:countryCode, countryCode),
            isTunnel = :isTunnel
        WHERE id = :id
        """
    )
    suspend fun updateGeoInfo(id: Long, countryCode: String?, isTunnel: Boolean)

    @Query(
        """
        UPDATE v2ray_configs
        SET packetLossPct = MAX(COALESCE(packetLossPct, 0), :loss),
            stabilityScore = MIN(COALESCE(stabilityScore, 100), :score)
        WHERE id = :id
        """
    )
    suspend fun recordLiveInstability(id: Long, loss: Int, score: Int)

    @Query(
        """
        UPDATE v2ray_configs
        SET telegramLatencyMs = :latencyMs,
            telegramLossPct = :packetLossPct,
            telegramScore = :stabilityScore,
            jitterMs = COALESCE(:jitterMs, jitterMs),
            lastTestedAt = :testedAt
        WHERE id = :id
        """
    )
    suspend fun updateTelegramMetrics(
        id: Long,
        latencyMs: Int,
        jitterMs: Int?,
        packetLossPct: Int?,
        stabilityScore: Int?,
        testedAt: Long
    )

    @Query(
        """
        UPDATE v2ray_configs
        SET instagramLatencyMs = :latencyMs,
            instagramLossPct = :packetLossPct,
            instagramScore = :stabilityScore,
            jitterMs = COALESCE(:jitterMs, jitterMs),
            lastTestedAt = :testedAt
        WHERE id = :id
        """
    )
    suspend fun updateInstagramMetrics(
        id: Long,
        latencyMs: Int,
        jitterMs: Int?,
        packetLossPct: Int?,
        stabilityScore: Int?,
        testedAt: Long
    )

    @Query(
        """
        UPDATE v2ray_configs
        SET youtubeLatencyMs = :latencyMs,
            youtubeLossPct = :packetLossPct,
            youtubeScore = :stabilityScore,
            jitterMs = COALESCE(:jitterMs, jitterMs),
            lastTestedAt = :testedAt
        WHERE id = :id
        """
    )
    suspend fun updateYoutubeMetrics(
        id: Long,
        latencyMs: Int,
        jitterMs: Int?,
        packetLossPct: Int?,
        stabilityScore: Int?,
        testedAt: Long
    )

    @Query(
        """
        UPDATE v2ray_configs
        SET gamingLatencyMs = :latencyMs,
            gamingJitterMs = :jitterMs,
            gamingLossPct = :packetLossPct,
            gamingScore = :stabilityScore,
            lastTestedAt = :testedAt
        WHERE id = :id
        """
    )
    suspend fun updateGamingMetrics(
        id: Long,
        latencyMs: Int,
        jitterMs: Int?,
        packetLossPct: Int?,
        stabilityScore: Int?,
        testedAt: Long
    )

    @Query("UPDATE v2ray_configs SET isPinned = :pinned WHERE id = :id")
    suspend fun setPinned(id: Long, pinned: Boolean)

    @Query("DELETE FROM v2ray_configs WHERE id = :id")
    suspend fun deleteConfigById(id: Long)

    @Query("DELETE FROM v2ray_configs WHERE subscriptionId = :subscriptionId")
    suspend fun deleteConfigsBySubscriptionId(subscriptionId: Long)

    @Query("DELETE FROM v2ray_configs WHERE latencyMs = -1")
    suspend fun deleteFailedConfigs(): Int

    @Query("SELECT * FROM subscriptions ORDER BY lastUpdatedAt DESC")
    fun observeAllSubscriptions(): Flow<List<SubscriptionEntity>>

    @Query("SELECT * FROM subscriptions WHERE url = :url OR (lower(substr(url, 1, instr(url, ':'))) || substr(url, instr(url, ':') + 1)) = :url LIMIT 1")
    suspend fun getSubscriptionByUrl(url: String): SubscriptionEntity?

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun upsertSubscription(subscription: SubscriptionEntity): Long

    @Query("DELETE FROM subscriptions WHERE id = :id")
    suspend fun deleteSubscriptionById(id: Long)
}
