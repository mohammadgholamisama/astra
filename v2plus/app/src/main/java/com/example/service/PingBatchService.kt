package com.example.service

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import com.example.MainActivity
import com.example.R
import com.example.data.local.dao.MetricBatchEntry
import com.example.data.model.TargetService
import com.example.data.repository.ConfigRepository
import com.example.domain.ping.PingEngine
import dagger.hilt.android.AndroidEntryPoint
import javax.inject.Inject
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext

@AndroidEntryPoint
class PingBatchService : Service() {
    @Inject lateinit var controller: PingBatchController
    @Inject lateinit var repository: ConfigRepository
    @Inject lateinit var pingEngine: PingEngine

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private var activeJob: Job? = null
    private var lastStartId = 0

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        lastStartId = startId
        showNotification()
        val request = controller.takePending()
        if (request == null) {
            if (activeJob?.isActive != true) stopSelfResult(startId)
            return START_NOT_STICKY
        }

        val previous = activeJob
        val next = scope.launch(start = CoroutineStart.LAZY) {
            try {
                previous?.join()
                withContext(Dispatchers.IO) { runMeasurements(request) }
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (error: Exception) {
                android.util.Log.w("v2PlusPingBatch", "Probe batch interrupted: ${error.javaClass.simpleName}")
                controller.fail(request)
            } finally {
                controller.finish(request)
                if (activeJob === coroutineContext[Job] && !controller.progress.value.isRunning) {
                    stopSelfResult(lastStartId)
                }
            }
        }
        activeJob = next
        if (controller.attach(request, next)) {
            next.start()
        } else {
            next.cancel()
            if (!controller.progress.value.isRunning) stopSelfResult(startId)
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        scope.cancel()
        super.onDestroy()
    }

    private fun showNotification() {
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL_ID, getString(R.string.ping_test_running), NotificationManager.IMPORTANCE_LOW)
        )
        val openApp = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        startForeground(
            NOTIFICATION_ID,
            NotificationCompat.Builder(this, CHANNEL_ID)
                .setSmallIcon(R.drawable.ic_qs_tile)
                .setContentTitle(getString(R.string.ping_test_running))
                .setContentIntent(openApp)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setCategory(NotificationCompat.CATEGORY_PROGRESS)
                .build()
        )
    }

    private suspend fun runMeasurements(request: PingBatchController.Request) {
        val wakeLock = getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "v2Plus:PingBatch")
        val resultsMutex = Mutex()
        val pending = ArrayList<MetricBatchEntry>()
        var completed = 0
        var successful = 0
        val qualityRun = repository.beginQualityRun(request.configs)

        suspend fun flush() {
            if (pending.isEmpty()) return
            val saved = pending.mapTo(HashSet()) { it.configId }
            repository.updateMetricsBatchForService(TargetService.GENERAL, pending.toList())
            pending.clear()
            controller.publish(request) {
                it.copy(completed = completed, successful = successful, testingIds = it.testingIds - saved)
            }
        }

        wakeLock.acquire(60 * 60 * 1000L)
        try {
            coroutineScope {
                // Older results should become visible even if the remaining
                // network probes take several more seconds to finish.
                val metricWriter = launch {
                    while (true) {
                        delay(250L)
                        resultsMutex.withLock { flush() }
                    }
                }
                try {
                    pingEngine.measureBatch(
                        configs = request.configs,
                        timeoutMs = request.timeoutMs,
                        targetService = TargetService.GENERAL,
                        onStartItem = {},
                        onResult = { id, measurement ->
                            resultsMutex.withLock {
                                qualityRun?.record?.invoke(id, measurement)
                                pending += MetricBatchEntry(
                                    configId = id,
                                    latencyMs = measurement.latencyMs,
                                    jitterMs = measurement.jitterMs,
                                    packetLossPct = measurement.packetLossPct,
                                    stabilityScore = measurement.stabilityScore,
                                    countryCode = measurement.countryCode,
                                    isTunnel = measurement.isTunnel,
                                    firstResponseMs = measurement.firstResponseMs,
                                    worstMs = measurement.worstMs,
                                    transferMs = measurement.transferMs
                                )
                                completed++
                                if (measurement.latencyMs > 0) successful++
                            }
                        }
                    )
                } finally {
                    metricWriter.cancelAndJoin()
                }
            }
        } finally {
            try {
                withContext(NonCancellable) {
                    flush()
                    if (completed == request.configs.size) qualityRun?.finish?.invoke()
                    android.util.Log.i("v2PlusPingBatch", "Probe batch finished: completed=$completed successful=$successful total=${request.configs.size}")
                }
            } finally {
                if (wakeLock.isHeld) wakeLock.release()
            }
        }
    }

    private companion object {
        const val CHANNEL_ID = "v2plus_ping_tests"
        const val NOTIFICATION_ID = 2049
    }
}
