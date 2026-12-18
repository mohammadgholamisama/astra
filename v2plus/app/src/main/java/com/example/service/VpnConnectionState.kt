package com.example.service

import com.example.data.local.entity.V2RayConfigEntity
import javax.inject.Inject
import javax.inject.Singleton
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow

sealed interface VpnConnectionState {
    data object Disconnected : VpnConnectionState
    data class Connecting(val config: V2RayConfigEntity) : VpnConnectionState
    data class Connected(
        val config: V2RayConfigEntity,
        val connectedAtMillis: Long,
        val downloadBytesPerSec: Long = 0L,
        val uploadBytesPerSec: Long = 0L,
        val totalDownloadBytes: Long = 0L,
        val totalUploadBytes: Long = 0L,
        val activeLatencyMs: Int? = null,
        val activeJitterMs: Int? = null,
        val healthRevision: Long = 0
    ) : VpnConnectionState

    data class Error(val message: String) : VpnConnectionState
}

@Singleton
class VpnStateHolder @Inject constructor() {
    private val _state = MutableStateFlow<VpnConnectionState>(VpnConnectionState.Disconnected)
    val state: StateFlow<VpnConnectionState> = _state.asStateFlow()

    private val _errors = MutableSharedFlow<String>(extraBufferCapacity = 4)
    val errors: SharedFlow<String> = _errors.asSharedFlow()

    fun update(newState: VpnConnectionState) {
        _state.value = newState
    }

    fun updateIfCurrent(previous: VpnConnectionState, next: VpnConnectionState): Boolean =
        _state.compareAndSet(previous, next)

    fun emitError(message: String) {
        _errors.tryEmit(message)
    }
}
