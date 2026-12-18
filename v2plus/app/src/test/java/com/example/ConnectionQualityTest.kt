package com.example

import com.example.data.local.entity.V2RayConfigEntity
import com.example.domain.ping.connectionCost
import com.example.domain.ping.evaluateSamples
import com.example.domain.ping.pingFirstConfigOrder
import com.example.domain.ping.prioritizeActiveConfigs
import com.example.service.PingBatchProgress
import com.example.domain.ping.orderedCandidates
import com.example.domain.ping.withTransfer
import org.junit.Assert.*
import org.junit.Test

class ConnectionQualityTest {
    private fun config(id: Long) = V2RayConfigEntity(
        id = id, remark = "test", protocol = "vless", host = "example.test", port = 443, rawUri = "test-$id"
    )

    @Test fun flagsAndIranianNamesDoNotProveIranianRouting() {
        val geo = com.example.domain.geo.ServerGeoResolver
        assertFalse(geo.inferInitialGeo("🇮🇷 Tunnel", "cloudflare.ir", "iran.ir").isTunnel)
        assertFalse(geo.isIranIpAddress("104.16.0.1"))
        assertFalse(geo.isIranIpAddress("1.1.1.1"))
        assertFalse(geo.isIranIpAddress("5.160.0.1"))
        assertTrue(geo.isIranIpAddress("2.144.0.1"))
    }

    @Test fun firstBatchSpansTheListAndNoEntryIsSkipped() {
        val all = (1L..76).map(::config)
        val candidates = orderedCandidates(all, 6)
        assertTrue(candidates.take(6).any { it.id > 60 })
        assertEquals(all, candidates.sortedBy { it.id })
        assertTrue(orderedCandidates(emptyList(), 6).isEmpty())
    }

    @Test fun pinnedAndPreviouslyVerifiedCandidatesGoFirst() {
        val pinned = config(7).copy(isPinned = true)
        val verified = config(8).copy(latencyMs = 180, transferMs = 730)
        val list = orderedCandidates(listOf(config(1), config(2).copy(latencyMs = -1), verified, pinned), 6)
        assertEquals(listOf(7L, 8L, 1L, 2L), list.map { it.id })
    }

    @Test fun sameMeasuredBurstHasSameRoundedMedianAndJitter() {
        val metrics = evaluateSamples(listOf(239095500L, 162233292L, 213352750L, 248583584L, 614979833L))
        assertEquals(239, metrics.latencyMs)
        assertEquals(132, metrics.jitterMs)
        assertEquals(615, metrics.worstMs)
    }

    @Test fun failedPayloadDoesNotErasePingOrRankAsHealthy() {
        val baseline = evaluateSamples(List(5) { 55_000_000L })
        val unverified = baseline.withTransfer(100, -1)
        assertEquals(55, unverified.latencyMs)
        assertTrue(unverified.stabilityScore <= 30)
        assertTrue(connectionCost(55, 0, 0, -1) > connectionCost(200, 30, 0, 500))
        assertTrue(baseline.withTransfer(5000, 5400).stabilityScore < baseline.withTransfer(400, 600).stabilityScore)
    }

    @Test fun timeoutsAreNotBridgedAndSlowSuccessIsNotATimeout() {
        val result = evaluateSamples(listOf(5000000000L, 5100000000L, null, 4700000000L, 4700000000L))
        assertEquals(4850, result.latencyMs)
        assertEquals(50, result.jitterMs)
        assertEquals(20, result.packetLossPct)
    }
    @Test fun pingThenJitterOrdersReachableConfigs() {
        val slower = config(1).copy(latencyMs = 180, jitterMs = 4)
        val samePing = config(2).copy(latencyMs = 60, jitterMs = 4)
        val moreJitter = config(3).copy(latencyMs = 60, jitterMs = 40)
        val fastestWithoutJitter = config(4).copy(latencyMs = 30)
        val failed = config(5).copy(latencyMs = -1)
        val samePingWithoutJitter = config(6).copy(latencyMs = 60)
        val sorted = listOf(slower, failed, moreJitter, fastestWithoutJitter, samePing, samePingWithoutJitter)
            .sortedWith(pingFirstConfigOrder())
        assertEquals(listOf(4L, 2L, 3L, 6L, 1L, 5L), sorted.map { it.id })
    }

    @Test fun freshPingResultsMoveUpBeforeTheBatchCompletes() {
        val oldFast = config(1).copy(latencyMs = 10, jitterMs = 0, lastTestedAt = 500)
        val oldSlow = config(2).copy(latencyMs = 200, lastTestedAt = 500)
        val fresh = config(3).copy(latencyMs = 60, lastTestedAt = 1200)
        val duringBatch = pingFirstConfigOrder(startedAt = 1000, targetIds = setOf(1L, 2L, 3L))
        val partial = listOf(oldFast, oldSlow, fresh)
        assertEquals(3L, partial.sortedWith(duringBatch).first().id)

        val next = oldSlow.copy(latencyMs = 20, lastTestedAt = 1300)
        assertEquals(listOf(2L, 3L, 1L), listOf(oldFast, next, fresh).sortedWith(duringBatch).map { it.id })
    }

    @Test fun connectedThenSelectedTakePriorityOverPinnedAndFasterConfigs() {
        val pinned = config(1).copy(isPinned = true)
        val fast = config(2).copy(latencyMs = 10)
        val selected = config(3).copy(latencyMs = 300)
        val connected = config(4).copy(latencyMs = -1)
        val visible = listOf(fast, connected, pinned, selected)

        val manualOrder = compareBy<V2RayConfigEntity>({ !it.isPinned }, { it.id })
        for (remainingOrder in listOf(pingFirstConfigOrder(), manualOrder)) {
            fun orderedIds(connectedId: Long?, selectedId: Long?) = visible
                .sortedWith(prioritizeActiveConfigs(connectedId, selectedId, remainingOrder))
                .map { it.id }

            assertEquals(listOf(4L, 3L, 1L, 2L), orderedIds(4L, 3L))
            assertEquals(listOf(3L, 1L, 2L, 4L), orderedIds(null, 3L))
            assertEquals(listOf(4L, 1L, 2L, 3L), orderedIds(4L, 4L))
            assertEquals(listOf(3L, 1L, 2L, 4L), orderedIds(99L, 3L))
        }
    }

    @Test fun progressIsVisibleOnlyUntilTheLastResultOrCancellation() {
        val running = PingBatchProgress(isRunning = true, total = 3, completed = 1, successful = 1)
        assertTrue(running.showProgress)
        assertFalse(running.copy(completed = 3, successful = 2).showProgress)
        assertFalse(running.copy(isRunning = false).showProgress)
        assertFalse(PingBatchProgress().showProgress)
    }

    @Test fun oldPingStaysHiddenUntilFreshDbRowArrives() {
        val old = config(1).copy(lastTestedAt = 500L)
        val progress = PingBatchProgress(isRunning = true, startedAt = 1000L,
            targetIds = setOf(1L, 2L), testingIds = setOf(2L))
        assertTrue(progress.isTesting(old))
        assertFalse(progress.isTesting(old.copy(lastTestedAt = 1200L)))
        assertTrue(progress.isTesting(config(2)))
        assertFalse(progress.isTesting(config(3)))
    }
}
