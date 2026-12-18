package com.example.service

import android.content.Context
import android.content.Intent
import androidx.core.content.ContextCompat
import com.example.data.local.entity.V2RayConfigEntity
import dagger.hilt.android.qualifiers.ApplicationContext
import javax.inject.Inject
import javax.inject.Singleton
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow

data class PingBatchProgress(
    val isRunning: Boolean = false,
    val completed: Int = 0,
    val successful: Int = 0,
    val total: Int = 0,
    val testingIds: Set<Long> = emptySet(),
    val targetIds: Set<Long> = emptySet(),
    val startedAt: Long = 0L
) {
    val showProgress: Boolean get() = isRunning && completed < total

    fun isTesting(config: V2RayConfigEntity): Boolean =
        isRunning && config.id in targetIds &&
            (config.id in testingIds || (config.lastTestedAt ?: 0L) < startedAt)
}

@Singleton
class PingBatchController @Inject constructor(
    @ApplicationContext private val context: Context
) {
    internal class Request(
        val configs: List<V2RayConfigEntity>,
        val timeoutMs: Int
    )

    private var current: Request? = null
    private var pending: Request? = null
    private var job: Job? = null
    private val _progress = MutableStateFlow(PingBatchProgress())
    val progress = _progress.asStateFlow()
    private val _errors = MutableSharedFlow<Unit>(extraBufferCapacity = 1)
    val errors = _errors.asSharedFlow()

    @Synchronized
    fun start(configs: List<V2RayConfigEntity>, timeoutMs: Int) {
        if (configs.isEmpty() || current != null) return
        val request = Request(configs.distinctBy { it.id }, timeoutMs)
        current = request
        pending = request
        val targetIds = request.configs.mapTo(HashSet()) { it.id }
        _progress.value = PingBatchProgress(
            isRunning = true,
            total = request.configs.size,
            testingIds = targetIds,
            targetIds = targetIds,
            startedAt = System.currentTimeMillis()
        )
        try {
            ContextCompat.startForegroundService(context, Intent(context, PingBatchService::class.java))
        } catch (_: IllegalStateException) {
            fail(request)
        } catch (_: SecurityException) {
            fail(request)
        }
    }

    @Synchronized
    fun cancel() {
        current = null
        pending = null
        job?.cancel()
        job = null
        _progress.value = PingBatchProgress()
    }

    @Synchronized
    internal fun takePending(): Request? = pending.also { pending = null }

    @Synchronized
    internal fun attach(request: Request, running: Job): Boolean {
        if (current !== request) return false
        job = running
        return true
    }

    @Synchronized
    internal fun publish(request: Request, update: (PingBatchProgress) -> PingBatchProgress) {
        if (current === request) _progress.value = update(_progress.value)
    }

    @Synchronized
    internal fun finish(request: Request) {
        if (current !== request) return
        current = null
        pending = null
        job = null
        _progress.value = PingBatchProgress()
    }

    @Synchronized
    internal fun fail(request: Request) {
        if (current !== request) return
        finish(request)
        _errors.tryEmit(Unit)
    }
}
