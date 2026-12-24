package com.example.service

import android.app.PendingIntent
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.net.VpnService
import android.os.Build
import android.service.quicksettings.Tile
import android.service.quicksettings.TileService
import com.example.MainActivity
import com.example.R
import com.example.data.model.AppLanguage
import com.example.data.preferences.UserPreferencesRepository
import com.example.data.repository.ConfigRepository
import com.example.ui.i18n.stringsForLanguage
import dagger.hilt.android.AndroidEntryPoint
import javax.inject.Inject
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch

/**
 * Android Quick Settings Tile for v2Plus:
 * - Single tap: toggles VPN connection (connects selected/first config or disconnects if active).
 *   If VPN permission has not been granted yet or no config exists, opens MainActivity.
 * - Long press: handled by Android via android.service.quicksettings.action.QS_TILE_PREFERENCES
 *   registered on MainActivity in AndroidManifest.xml to open the app directly.
 */
@AndroidEntryPoint
class NoraRayTileService : TileService() {

    @Inject lateinit var vpnStateHolder: VpnStateHolder
    @Inject lateinit var configRepository: ConfigRepository
    @Inject lateinit var preferencesRepository: UserPreferencesRepository

    private val tileScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private var listenJob: Job? = null

    companion object {
        private const val REQUEST_CODE_OPEN_APP = 2049

        fun requestUpdate(context: Context) {
            runCatching {
                requestListeningState(
                    context.applicationContext,
                    ComponentName(context.applicationContext, NoraRayTileService::class.java)
                )
            }
        }
    }

    override fun onTileAdded() {
        super.onTileAdded()
        tileScope.launch {
            val lang = runCatching { preferencesRepository.preferencesFlow.first().language }
                .getOrDefault(AppLanguage.FA)
            applyTileState(vpnStateHolder.state.value, lang)
        }
    }

    override fun onStartListening() {
        super.onStartListening()
        listenJob?.cancel()
        listenJob = tileScope.launch {
            combine(
                vpnStateHolder.state,
                preferencesRepository.preferencesFlow
            ) { state, prefs ->
                state to prefs.language
            }.collect { (state, language) ->
                applyTileState(state, language)
            }
        }
    }

    override fun onStopListening() {
        listenJob?.cancel()
        listenJob = null
        super.onStopListening()
    }

    override fun onClick() {
        super.onClick()
        tileScope.launch {
            val currentState = vpnStateHolder.state.value
            val language = runCatching { preferencesRepository.preferencesFlow.first().language }
                .getOrDefault(AppLanguage.FA)

            when (currentState) {
                is VpnConnectionState.Connected,
                is VpnConnectionState.Connecting -> {
                    NoraRayVpnService.stopVpn(this@NoraRayTileService)
                    applyTileState(VpnConnectionState.Disconnected, language)
                }

                is VpnConnectionState.Disconnected,
                is VpnConnectionState.Error -> {
                    val prefs = runCatching { preferencesRepository.preferencesFlow.first() }.getOrNull()
                    val selectedConfig = prefs?.selectedConfigId?.let { id ->
                        configRepository.getConfigById(id)
                    } ?: configRepository.getAllConfigsOnce().firstOrNull()

                    if (selectedConfig == null) {
                        openApp(autoConnectConfigId = null)
                        return@launch
                    }

                    val needsVpnPermission = (prefs?.connectionMode ?: com.example.data.model.ConnectionMode.TUN_AND_PROXY) ==
                        com.example.data.model.ConnectionMode.TUN_AND_PROXY
                    if (!getSharedPreferences("app_setup", MODE_PRIVATE).getBoolean("tunnel_notice_v1", false)) {
                        openApp(autoConnectConfigId = selectedConfig.id)
                        return@launch
                    }
                    val prepareIntent = if (needsVpnPermission) VpnService.prepare(this@NoraRayTileService) else null
                    if (prepareIntent != null) {
                        // VPN permission not yet granted: open MainActivity to request permission & connect
                        openApp(autoConnectConfigId = selectedConfig.id)
                        return@launch
                    }

                    if (prefs?.selectedConfigId != selectedConfig.id) {
                        preferencesRepository.setSelectedConfigId(selectedConfig.id)
                    }
                    applyTileState(VpnConnectionState.Connecting(selectedConfig), language)
                    NoraRayVpnService.startConnect(this@NoraRayTileService, selectedConfig.id)
                }
            }
        }
    }

    override fun onDestroy() {
        listenJob?.cancel()
        tileScope.cancel()
        super.onDestroy()
    }

    private fun applyTileState(state: VpnConnectionState, language: AppLanguage) {
        val tile = qsTile ?: return
        val strings = stringsForLanguage(language)

        tile.label = strings.appName

        when (state) {
            is VpnConnectionState.Connected -> {
                tile.state = Tile.STATE_ACTIVE
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    tile.subtitle = state.config.remark.ifBlank { strings.statusConnected }
                }
            }

            is VpnConnectionState.Connecting -> {
                tile.state = Tile.STATE_ACTIVE
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    tile.subtitle = strings.statusConnecting
                }
            }

            is VpnConnectionState.Disconnected,
            is VpnConnectionState.Error -> {
                tile.state = Tile.STATE_INACTIVE
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    tile.subtitle = strings.qsTileDisconnected
                }
            }
        }

        tile.updateTile()
    }

    private fun openApp(autoConnectConfigId: Long?) {
        val intent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or
                Intent.FLAG_ACTIVITY_SINGLE_TOP or
                Intent.FLAG_ACTIVITY_CLEAR_TOP
            if (autoConnectConfigId != null) {
                putExtra(MainActivity.EXTRA_AUTO_CONNECT_CONFIG_ID, autoConnectConfigId)
            }
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            val pendingIntent = PendingIntent.getActivity(
                this,
                REQUEST_CODE_OPEN_APP,
                intent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            startActivityAndCollapse(pendingIntent)
        } else {
            @Suppress("DEPRECATION")
            startActivityAndCollapse(intent)
        }
    }
}
