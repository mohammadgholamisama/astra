package com.example

import com.example.domain.ping.connectionCost
import com.example.domain.ping.evaluateSamples
import com.example.domain.ping.medianMs
import com.example.service.RecoveryPolicy
import com.example.domain.ping.incompleteProbe
import org.junit.Assert.*
import org.junit.Test

class ProbeMetricsTest {
    @Test fun medianHandlesSpikesAndEvenCounts() {
        assertEquals(102, medianMs(listOf(102_000_000L, 900_000_000L, 100_000_000L)))
        assertEquals(103, medianMs(listOf(105_000_000L, 100_000_000L)))
    }

    @Test fun jitterRoundsOnlyAfterTakingDifferences() {
        val result = evaluateSamples(listOf(10_900_000L, 11_100_000L, 10_900_000L))
        assertEquals(11, result.latencyMs)
        assertEquals(0, result.jitterMs)
        assertEquals(0, result.packetLossPct)
    }

    @Test fun gapsBreakJitterPairs() {
        val result = evaluateSamples(listOf(100_000_000L, 120_000_000L, null, 300_000_000L, 310_000_000L))
        assertEquals(210, result.latencyMs)
        assertEquals(15, result.jitterMs)
        assertEquals(20, result.packetLossPct)
        assertNull(evaluateSamples(listOf(100_000_000L, null, 110_000_000L)).jitterMs)
    }

    @Test fun tooFewSuccessesPreserveObservedLoss() {
        val result = evaluateSamples(listOf(null, 10_000_000L, null, 11_000_000L, null))
        assertEquals(-1, result.latencyMs)
        assertEquals(60, result.packetLossPct)
        assertEquals(100, evaluateSamples(emptyList()).packetLossPct)
    }

    @Test fun stableServerBeatsLossyFastServer() {
        assertTrue(connectionCost(140, 10, 0) < connectionCost(60, 90, 33))
    }

    @Test fun recoveryRequiresRepeatedFailuresAndRetriesAfterCooldown() {
        val policy = RecoveryPolicy()
        assertFalse(policy.shouldCheck(-1, 0))
        assertFalse(policy.shouldCheck(80, 1000))
        assertFalse(policy.shouldCheck(-1, 2000))
        assertTrue(policy.shouldCheck(-1, 3000))
        assertFalse(policy.shouldCheck(-1, 62000))
        assertTrue(policy.shouldCheck(-1, 63000))
    }
    @Test fun goodPingDoesNotHideRepeatedSlowTransfers() {
        val policy = RecoveryPolicy()
        assertFalse(policy.shouldCheck(80, 0, transferMs = 2800))
        assertFalse(policy.shouldCheck(78, 12000))
        assertTrue(policy.shouldCheck(76, 31000, transferMs = -1))
        assertTrue(policy.needsReplacement)
        assertFalse(policy.shouldCheck(80, 43000, transferMs = 700))
        assertFalse(policy.needsReplacement)
    }
    @Test fun initialSuccessfulRequestCannotProduceOneHundredPercentLoss() {
        val result = incompleteProbe(80_000_000L, 300, listOf(null, null, null, null))
        assertEquals(80, result.latencyMs)
        assertEquals(80, result.packetLossPct)
        assertEquals(null, result.jitterMs)
    }
}
