package com.example.ui.viewmodel

import android.content.Context
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.example.data.local.entity.SubscriptionEntity
import com.example.data.model.AppLanguage
import com.example.data.model.AppThemeMode
import com.example.data.model.ConnectionMode
import com.example.data.model.UserPreferences
import com.example.data.preferences.UserPreferencesRepository
import com.example.data.repository.ConfigRepository
import com.example.service.NoraRayTileService
import com.example.service.NoraRayVpnService
import com.example.service.VpnConnectionState
import com.example.service.VpnStateHolder
import com.example.ui.i18n.subscriptionResult
import com.example.ui.i18n.stringsForLanguage
import dagger.hilt.android.lifecycle.HiltViewModel
import dagger.hilt.android.qualifiers.ApplicationContext
import javax.inject.Inject
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch

data class SettingsUiState(
    val preferences: UserPreferences = UserPreferences(),
    val subscriptions: List<SubscriptionEntity> = emptyList(),
    val refreshingSubId: Long? = null
)

@HiltViewModel
class SettingsViewModel @Inject constructor(
    @ApplicationContext private val appContext: Context,
    private val preferencesRepository: UserPreferencesRepository,
    private val configRepository: ConfigRepository,
    private val vpnStateHolder: VpnStateHolder
) : ViewModel() {

    private val refreshingSubId = MutableStateFlow<Long?>(null)

    private val _messages = MutableSharedFlow<String>()
    val messages: SharedFlow<String> = _messages.asSharedFlow()

    val uiState: StateFlow<SettingsUiState> = combine(
        preferencesRepository.preferencesFlow,
        configRepository.allSubscriptions,
        refreshingSubId
    ) { prefs, subs, refreshingId ->
        SettingsUiState(
            preferences = prefs,
            subscriptions = subs,
            refreshingSubId = refreshingId
        )
    }.stateIn(
        scope = viewModelScope,
        started = SharingStarted.WhileSubscribed(5000L),
        initialValue = SettingsUiState()
    )

    fun setLanguage(language: AppLanguage) {
        viewModelScope.launch {
            preferencesRepository.setLanguage(language)
            NoraRayTileService.requestUpdate(appContext)
            val state = vpnStateHolder.state.value
            if (state is VpnConnectionState.Connected || state is VpnConnectionState.Connecting) {
                NoraRayVpnService.refreshNotificationLanguage(appContext)
            }
        }
    }

    fun setThemeMode(themeMode: AppThemeMode) {
        viewModelScope.launch { preferencesRepository.setThemeMode(themeMode) }
    }

    fun setAutoPingOnImport(enabled: Boolean) {
        viewModelScope.launch { preferencesRepository.setAutoPingOnImport(enabled) }
    }

    fun setAutoSortByPing(enabled: Boolean) {
        viewModelScope.launch { preferencesRepository.setAutoSortByPing(enabled) }
    }

    fun setPingTimeoutMs(timeoutMs: Int) {
        viewModelScope.launch { preferencesRepository.setPingTimeoutMs(timeoutMs) }
    }

    fun setConnectionMode(mode: ConnectionMode) {
        viewModelScope.launch {
            preferencesRepository.setConnectionMode(mode)
            if (vpnStateHolder.state.value is VpnConnectionState.Connected) {
                NoraRayVpnService.reloadSettingsIfRunning(appContext)
            }
        }
    }

    fun toggleExcludedApp(packageName: String) {
        viewModelScope.launch {
            preferencesRepository.toggleExcludedApp(packageName)
            if (vpnStateHolder.state.value is VpnConnectionState.Connected) {
                NoraRayVpnService.reloadSettingsIfRunning(appContext)
            }
        }
    }

    fun clearExcludedApps() {
        viewModelScope.launch {
            preferencesRepository.setExcludedAppPackages(emptySet())
            if (vpnStateHolder.state.value is VpnConnectionState.Connected) {
                NoraRayVpnService.reloadSettingsIfRunning(appContext)
            }
        }
    }

    fun refreshSubscription(sub: SubscriptionEntity) {
        viewModelScope.launch {
            val strings = stringsForLanguage(uiState.value.preferences.language)
            refreshingSubId.value = sub.id
            val result = configRepository.fetchAndImportSubscription(sub.name, sub.url)
            refreshingSubId.value = null
            result.onSuccess { summary ->
                _messages.emit(strings.subscriptionResult(summary))
            }.onFailure { err ->
                _messages.emit(strings.msgSubFailed(err.message ?: "Error"))
            }
        }
    }

    fun deleteSubscription(subId: Long) {
        viewModelScope.launch {
            configRepository.deleteSubscription(subId)
            val strings = stringsForLanguage(uiState.value.preferences.language)
            _messages.emit(strings.msgDeletedConfig)
        }
    }

    fun cleanUnreachableConfigs() {
        viewModelScope.launch {
            val removed = configRepository.deleteFailedConfigs()
            val strings = stringsForLanguage(uiState.value.preferences.language)
            _messages.emit(strings.msgCleanedFailed(removed))
        }
    }
}
