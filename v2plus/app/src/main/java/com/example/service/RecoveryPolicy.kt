package com.example.service

/** Scoped to one tunnel. Wait for repeated symptoms and back off searches. */
internal class RecoveryPolicy {
    companion object {
        const val SLOW_TRANSFER_MS = 2500
    }

    private var latencyFailures = 0
    private var transferFailures = 0
    private var nextCheckMs = 0L

    @Volatile
    var needsReplacement = false
        private set

    fun reset() {
        latencyFailures = 0
        transferFailures = 0
        nextCheckMs = 0L
        needsReplacement = false
    }

    fun shouldCheck(latencyMs: Int, nowMs: Long, transferMs: Int? = null): Boolean {
        latencyFailures = if (latencyMs > 0) 0 else latencyFailures + 1
        if (transferMs != null) {
            transferFailures = if (transferMs in 1 until SLOW_TRANSFER_MS) 0 else transferFailures + 1
        }
        needsReplacement = latencyFailures >= 2 || transferFailures >= 2
        if (!needsReplacement || nowMs < nextCheckMs) return false
        nextCheckMs = nowMs + 60_000L
        return true
    }
}
