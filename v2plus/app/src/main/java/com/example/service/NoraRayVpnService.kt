package com.example.service

import android.app.Notification
import kotlinx.coroutines.flow.collectLatest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.VpnService
import android.os.Build
import android.os.SystemClock
import androidx.core.app.NotificationCompat
import com.example.MainActivity
import com.example.R
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.AppLanguage
import com.example.data.model.ConnectionMode
import com.example.data.preferences.UserPreferencesRepository
import com.example.data.repository.ConfigRepository
import com.example.domain.ping.PingEngine
import com.example.ui.i18n.stringsForLanguage
import dagger.hilt.android.AndroidEntryPoint
import javax.inject.Inject
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

@AndroidEntryPoint
class NoraRayVpnService : VpnService() {

    @Inject lateinit var configRepository: ConfigRepository
    @Inject lateinit var preferencesRepository: UserPreferencesRepository
    @Inject lateinit var pingEngine: PingEngine
    @Inject lateinit var tunnelCoreEngine: TunnelCoreEngine
    @Inject lateinit var libboxRuntime: LibboxRuntime
    @Inject lateinit var vpnStateHolder: VpnStateHolder

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val transitionMutex = Mutex()
    private val transition = java.util.concurrent.atomic.AtomicLong()
    private var activeTransitionJob: Job? = null
    @Volatile private var autoFailoverJob: Job? = null
    @Volatile private var autoConnectEnabled = false
    @Volatile private var cachedLanguage: AppLanguage = AppLanguage.FA
    @Volatile private var cachedConnectionMode: ConnectionMode = ConnectionMode.TUN_AND_PROXY

    companion object {
        const val ACTION_CONNECT = "com.example.noraray.ACTION_CONNECT"
        const val ACTION_SWITCH_CONFIG = "com.example.noraray.ACTION_SWITCH_CONFIG"
        const val ACTION_DISCONNECT = "com.example.noraray.ACTION_DISCONNECT"
        const val ACTION_AUTO_CONNECT = "com.example.noraray.ACTION_AUTO_CONNECT"
        const val ACTION_RELOAD_SETTINGS = "com.example.noraray.ACTION_RELOAD_SETTINGS"
        const val ACTION_REFRESH_NOTIFICATION = "com.example.noraray.ACTION_REFRESH_NOTIFICATION"
        const val EXTRA_CONFIG_ID = "extra_config_id"

        private const val CHANNEL_ID = "noraray_vpn_channel"
        private const val NOTIFICATION_ID = 2048

        fun startConnect(context: Context, configId: Long) {
            val intent = Intent(context, NoraRayVpnService::class.java).apply {
                action = ACTION_CONNECT
                putExtra(EXTRA_CONFIG_ID, configId)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        /**
         * Fast, seamless hot-switch to another config while keeping the live VPN TUN interface up
         * so running apps never disconnect or lose session.
         */
        fun switchConfig(context: Context, configId: Long) {
            val intent = Intent(context, NoraRayVpnService::class.java).apply {
                action = ACTION_SWITCH_CONFIG
                putExtra(EXTRA_CONFIG_ID, configId)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        fun reloadSettingsIfRunning(context: Context) {
            val intent = Intent(context, NoraRayVpnService::class.java).apply {
                action = ACTION_RELOAD_SETTINGS
            }
            context.startService(intent)
        }

        fun refreshNotificationLanguage(context: Context) {
            val intent = Intent(context, NoraRayVpnService::class.java).apply {
                action = ACTION_REFRESH_NOTIFICATION
            }
            runCatching { context.startService(intent) }
        }

        fun stopVpn(context: Context) {
            val intent = Intent(context, NoraRayVpnService::class.java).apply {
                action = ACTION_DISCONNECT
            }
            context.startService(intent)
        }
    }

    override fun onCreate() {
        super.onCreate()
        libboxRuntime.registerProbeVpn(this)
        serviceScope.launch {
            vpnStateHolder.state.map {
                when (it) {
                    is VpnConnectionState.Connected -> it.config.id
                    is VpnConnectionState.Connecting -> it.config.id
                    else -> null
                }
            }.distinctUntilChanged().collectLatest { id ->
                if (id != null) configRepository.observeExists(id).collect { exists ->
                    if (!exists) transitionMutex.withLock {
                        val active = vpnStateHolder.state.value
                        if ((active is VpnConnectionState.Connected && active.config.id == id) ||
                            (active is VpnConnectionState.Connecting && active.config.id == id)) {
                            autoFailoverJob?.cancel()
                            disconnectAndStopInternal()
                        }
                    }
                }
            }
        }
        serviceScope.launch {
            preferencesRepository.preferencesFlow
                .map { it.autoConnectEnabled }
                .distinctUntilChanged()
                .collect { enabled ->
                    autoConnectEnabled = enabled
                    if (!enabled) {
                        autoFailoverJob?.cancel()
                        if (vpnStateHolder.state.value is VpnConnectionState.Error) disconnectAndStop()
                    }
                    val state = vpnStateHolder.state.value as? VpnConnectionState.Connected
                        ?: return@collect
                    getSystemService(NotificationManager::class.java)?.notify(
                        NOTIFICATION_ID,
                        buildNotification(state.config, state.activeLatencyMs, liveJitterMs = state.activeJitterMs)
                    )
                    if (enabled) tunnelCoreEngine.requestHealthRefresh()
                }
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_DISCONNECT -> {
                disconnectAndStop()
                return START_NOT_STICKY
            }

            ACTION_AUTO_CONNECT -> {
                if (vpnStateHolder.state.value is VpnConnectionState.Connected) {
                    serviceScope.launch { preferencesRepository.toggleAutoConnect() }
                }
            }

            ACTION_RELOAD_SETTINGS -> {
                val currentConfig = (vpnStateHolder.state.value as? VpnConnectionState.Connected)?.config
                if (currentConfig != null && tunnelCoreEngine.isRunning()) {
                    ensureNotificationChannel()
                    startForegroundCompat(buildNotification(config = currentConfig))
                    connectOrSwitchConfig(currentConfig.id, isHotSwitch = true)
                }
            }

            ACTION_REFRESH_NOTIFICATION -> {
                serviceScope.launch {
                    cachedLanguage = runCatching { preferencesRepository.preferencesFlow.first().language }
                        .getOrDefault(AppLanguage.FA)
                    val state = vpnStateHolder.state.value
                    val activeConfig = when (state) {
                        is VpnConnectionState.Connected -> state.config
                        is VpnConnectionState.Connecting -> state.config
                        else -> null
                    }
                    val livePing = (state as? VpnConnectionState.Connected)?.activeLatencyMs
                    if (activeConfig != null) {
                        val manager = getSystemService(NotificationManager::class.java)
                        manager?.notify(NOTIFICATION_ID, buildNotification(activeConfig, liveLatencyMs = livePing))
                    }
                }
            }

            ACTION_CONNECT, ACTION_SWITCH_CONFIG -> {
                val configId = intent.getLongExtra(EXTRA_CONFIG_ID, -1L)
                if (configId <= 0L) {
                    disconnectAndStop()
                    return START_NOT_STICKY
                }
                val isHotSwitch = intent.action == ACTION_SWITCH_CONFIG && tunnelCoreEngine.isRunning()
                val currentConfig = (vpnStateHolder.state.value as? VpnConnectionState.Connected)?.config
                ensureNotificationChannel()
                startForegroundCompat(buildNotification(config = if (isHotSwitch) currentConfig else null))
                connectOrSwitchConfig(configId, isHotSwitch = isHotSwitch)
            }
        }
        return START_NOT_STICKY
    }

    private fun connectOrSwitchConfig(
        configId: Long,
        isHotSwitch: Boolean,
        fromAutoFailover: Boolean = false,
        failedStarts: Set<Long> = emptySet()
    ) {
        if (!fromAutoFailover) {
            autoFailoverJob?.cancel()
        }
        val ticket = transition.incrementAndGet()
        activeTransitionJob?.cancel()
        activeTransitionJob = serviceScope.launch {
            transitionMutex.withLock {
                ensureActive()
                val switching = isHotSwitch || tunnelCoreEngine.isRunning()
                val config = configRepository.getConfigById(configId)
                if (config == null) {
                    if (!switching) {
                        vpnStateHolder.update(VpnConnectionState.Error("Selected config not found"))
                        disconnectAndStopInternal()
                    }
                    return@withLock
                }

                val prefs = runCatching { preferencesRepository.preferencesFlow.first() }.getOrNull()
                if (fromAutoFailover && prefs?.autoConnectEnabled != true) {
                    if (vpnStateHolder.state.value is VpnConnectionState.Error) disconnectAndStopInternal()
                    return@withLock
                }
                cachedLanguage = prefs?.language ?: AppLanguage.FA
                val connectionMode = prefs?.connectionMode ?: ConnectionMode.TUN_AND_PROXY
                val excludedApps = prefs?.excludedAppPackages ?: emptySet()
                cachedConnectionMode = connectionMode

                val previousConnected = vpnStateHolder.state.value as? VpnConnectionState.Connected
                val preservedStartTime = previousConnected?.connectedAtMillis ?: System.currentTimeMillis()
                ensureActive()
                if (previousConnected == null) {
                    vpnStateHolder.update(VpnConnectionState.Connecting(config))
                    NoraRayTileService.requestUpdate(this@NoraRayVpnService)
                }

                fun startTunnel(config: V2RayConfigEntity): Result<Unit> {
                    val recovery = RecoveryPolicy()
                    var failedHealthChecks = 0
                    var hasPassedHealthCheck = false
                    var consecutiveLoss = 0
                    var recordedLoss = 0
                    return tunnelCoreEngine.startOrSwitchTunnel(
                        vpnService = this@NoraRayVpnService,
                        config = config,
                        connectionMode = connectionMode,
                        excludedPackages = excludedApps,
                        scope = serviceScope,
                        onGeoDetected = { countryCode, isTunnel ->
                            serviceScope.launch {
                                configRepository.updateGeoInfo(config.id, countryCode, isTunnel)
                            }
                        }
                    ) { metrics ->
                        val livePing = metrics.latencyMs
                        val current = vpnStateHolder.state.value
                        if (current is VpnConnectionState.Connected && current.config.id == config.id) {
                            failedHealthChecks = if (livePing > 0) 0 else failedHealthChecks + 1
                            if (livePing > 0) hasPassedHealthCheck = true
                            val displayResult = !hasPassedHealthCheck || livePing > 0 || failedHealthChecks >= 2
                            val next = current.copy(
                                activeLatencyMs = if (displayResult) livePing else current.activeLatencyMs,
                                activeJitterMs = if (displayResult) metrics.jitterMs else current.activeJitterMs,
                                healthRevision = current.healthRevision + 1
                            )
                            if (vpnStateHolder.updateIfCurrent(current, next) &&
                                (next.activeLatencyMs != current.activeLatencyMs || next.activeJitterMs != current.activeJitterMs)) {
                                val manager = getSystemService(NotificationManager::class.java)
                                manager?.notify(NOTIFICATION_ID, buildNotification(config, livePing, liveJitterMs = metrics.jitterMs))
                            }
                            consecutiveLoss = if (metrics.packetLossPct > 0) consecutiveLoss + 1 else 0
                            if (consecutiveLoss >= 2 && metrics.packetLossPct > recordedLoss) {
                                recordedLoss = metrics.packetLossPct
                                serviceScope.launch {
                                    if (sameSession(current)) {
                                        configRepository.recordLiveInstability(config.id, metrics.packetLossPct, metrics.stabilityScore)
                                    }
                                }
                            }
                            if (autoConnectEnabled) {
                                if (recovery.shouldCheck(livePing, SystemClock.elapsedRealtime(), metrics.transferMs)) {
                                    runAutoConnectFailover(
                                        activeRecovery = recovery,
                                        maxTransferMs = if (livePing > 0) RecoveryPolicy.SLOW_TRANSFER_MS - 1 else null
                                    )
                                }
                            } else {
                                recovery.reset()
                            }
                        }
                    }
                }

                val result = startTunnel(config)
                if (ticket != transition.get()) return@withLock
                result.onSuccess {
                    vpnStateHolder.update(
                        VpnConnectionState.Connected(
                            config = config,
                            connectedAtMillis = if (switching) preservedStartTime else System.currentTimeMillis()
                        )
                    )
                    if (fromAutoFailover && coroutineContext[Job]?.isActive == true) {
                        preferencesRepository.setSelectedConfigId(config.id)
                        vpnStateHolder.emitError(stringsForLanguage(cachedLanguage).msgAutoConnectSwitched(config.remark))
                    }
                    val manager = getSystemService(NotificationManager::class.java)
                    manager?.notify(NOTIFICATION_ID, buildNotification(config))
                    NoraRayTileService.requestUpdate(this@NoraRayVpnService)
                }.onFailure { err ->
                    val reason = err.message ?: "VPN connection failed"
                    val restored = previousConnected != null && (
                        tunnelCoreEngine.isRunning() || startTunnel(previousConnected.config).isSuccess
                    )
                    if (previousConnected != null && restored) {
                        vpnStateHolder.update(previousConnected)
                        if (!fromAutoFailover && coroutineContext[Job]?.isActive == true &&
                            preferencesRepository.preferencesFlow.first().selectedConfigId == config.id
                        ) {
                            preferencesRepository.setSelectedConfigId(previousConnected.config.id)
                        }
                        val manager = getSystemService(NotificationManager::class.java)
                        manager?.notify(NOTIFICATION_ID, buildNotification(previousConnected.config))
                        NoraRayTileService.requestUpdate(this@NoraRayVpnService)
                    } else {
                        val failure = VpnConnectionState.Error(reason)
                        vpnStateHolder.update(failure)
                        if (prefs?.autoConnectEnabled == true && autoConnectEnabled) {
                            runAutoConnectFailover(failure, failedStarts + config.id)
                        } else {
                            disconnectAndStopInternal()
                        }
                    }
                    if (coroutineContext[Job]?.isActive == true) vpnStateHolder.emitError(reason)
                }
            }
        }
    }

    @Synchronized
    private fun runAutoConnectFailover(
        startupFailure: VpnConnectionState.Error? = null,
        failedStarts: Set<Long> = emptySet(),
        activeRecovery: RecoveryPolicy? = null,
        maxTransferMs: Int? = null
    ) {
        if (!autoConnectEnabled || autoFailoverJob?.isActive == true) return
        val current = vpnStateHolder.state.value as? VpnConnectionState.Connected
        if (current == null && startupFailure == null) return
        fun sameAttempt(): Boolean = if (current != null) sameSession(current)
            else vpnStateHolder.state.value === startupFailure
        autoFailoverJob = serviceScope.launch {
            val prefs = preferencesRepository.preferencesFlow.first()
            if (!sameAttempt()) return@launch
            if (!prefs.autoConnectEnabled) {
                if (startupFailure != null) disconnectAndStopInternal()
                return@launch
            }
            val strings = stringsForLanguage(cachedLanguage)
            val manager = getSystemService(NotificationManager::class.java)
            manager?.notify(NOTIFICATION_ID, buildNotification(current?.config, statusOverride = strings.msgAutoConnectChecking))

            // Keep checking the active tunnel while searching for a replacement.
            fun needsReplacement(): Boolean {
                return autoConnectEnabled && sameAttempt() &&
                    (startupFailure != null || activeRecovery?.needsReplacement == true)
            }

            val working = pingEngine.findVerifiedConfig(
                configs = configRepository.getAllConfigsOnce().filter { it.id != current?.config?.id && it.id !in failedStarts },
                timeoutMs = prefs.pingTimeoutMs,
                useFirstVerified = maxTransferMs == null,
                maxTransferMs = maxTransferMs,
                stillNeeded = ::needsReplacement
            )

            ensureActive()
            if (!sameAttempt()) return@launch
            if (working != null && needsReplacement()) {
                configRepository.saveProbe(working.first.id, working.second)
                if (preferencesRepository.preferencesFlow.first().autoConnectEnabled && needsReplacement()) {
                    autoFailoverJob = null
                    connectOrSwitchConfig(
                        configId = working.first.id,
                        isHotSwitch = tunnelCoreEngine.isRunning(),
                        fromAutoFailover = true,
                        failedStarts = failedStarts
                    )
                    return@launch
                }
            } else if (working == null && needsReplacement()) {
                vpnStateHolder.emitError(strings.msgAutoConnectNoWorking)
            }

            val latest = vpnStateHolder.state.value as? VpnConnectionState.Connected
            if (startupFailure != null && sameAttempt()) {
                disconnectAndStopInternal()
            } else if (latest != null && sameAttempt()) {
                manager?.notify(NOTIFICATION_ID, buildNotification(latest.config, latest.activeLatencyMs, liveJitterMs = latest.activeJitterMs))
            }
        }
    }

    private fun sameSession(previous: VpnConnectionState.Connected): Boolean {
        val current = vpnStateHolder.state.value as? VpnConnectionState.Connected
        return current?.config?.id == previous.config.id && current.connectedAtMillis == previous.connectedAtMillis
    }

    private fun disconnectAndStop() {
        val ticket = transition.incrementAndGet()
        autoFailoverJob?.cancel()
        activeTransitionJob?.cancel()
        vpnStateHolder.update(VpnConnectionState.Disconnected)
        serviceScope.launch {
            transitionMutex.withLock {
                if (ticket == transition.get()) disconnectAndStopInternal()
            }
        }
    }

    private fun disconnectAndStopInternal() {
        try {
            tunnelCoreEngine.stopTunnel()
        } finally {
            vpnStateHolder.update(VpnConnectionState.Disconnected)
            NoraRayTileService.requestUpdate(this)
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
        }
    }

    override fun onRevoke() {
        super.onRevoke()
        disconnectAndStop()
    }

    override fun onDestroy() {
        transition.incrementAndGet()
        serviceScope.cancel()
        tunnelCoreEngine.stopTunnel()
        vpnStateHolder.update(VpnConnectionState.Disconnected)
        libboxRuntime.unregisterProbeVpn(this)
        super.onDestroy()
    }

    private fun startForegroundCompat(notification: Notification) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun ensureNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                getString(R.string.vpn_notification_channel_name),
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = getString(R.string.vpn_notification_channel_desc)
                setShowBadge(false)
            }
            val manager = getSystemService(NotificationManager::class.java)
            manager?.createNotificationChannel(channel)
        }
    }

    private fun buildNotification(
        config: V2RayConfigEntity?,
        liveLatencyMs: Int? = null,
        statusOverride: String? = null,
        liveJitterMs: Int? = null
    ): Notification {
        val strings = stringsForLanguage(cachedLanguage)

        val openIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            },
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val disconnectIntent = PendingIntent.getService(
            this,
            1,
            Intent(this, NoraRayVpnService::class.java).apply {
                action = ACTION_DISCONNECT
            },
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val autoConnectIntent = PendingIntent.getService(
            this,
            2,
            Intent(this, NoraRayVpnService::class.java).apply {
                action = ACTION_AUTO_CONNECT
            },
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val modeTag = if (cachedConnectionMode == ConnectionMode.PROXY_ONLY) {
            "Proxy :${AndroidTunCoreEngine.DEFAULT_LOCAL_PROXY_PORT}"
        } else {
            "TUN + :${AndroidTunCoreEngine.DEFAULT_LOCAL_PROXY_PORT}"
        }

        val contentText = when {
            statusOverride != null -> statusOverride
            config != null -> buildString {
                append(config.remark)
                if (liveLatencyMs != null && liveLatencyMs > 0) {
                    append(" • ")
                    append(liveLatencyMs)
                    append(" ms")
                    if (liveJitterMs != null) {
                        append(" • ")
                        append(strings.jitterShort(liveJitterMs))
                    }
                }
                append(" • ")
                append(modeTag)
            }
            else -> strings.statusConnecting
        }

        val titleText = if (config != null) {
            "${strings.appName} • ${strings.statusConnected}"
        } else {
            "${strings.appName} • ${strings.statusConnecting}"
        }

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_qs_tile)
            .setContentTitle(titleText)
            .setContentText(contentText)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setContentIntent(openIntent)
            .addAction(
                0,
                strings.disconnectAction,
                disconnectIntent
            )
            .addAction(
                0,
                "${strings.autoConnectAction} • ${if (autoConnectEnabled) strings.statusOn else strings.statusOff}",
                autoConnectIntent
            )
            .build()
    }
}
