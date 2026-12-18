package com.example.ui.viewmodel

import android.content.Context
import androidx.compose.runtime.Immutable
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.example.data.local.entity.SubscriptionEntity
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.UserPreferences
import com.example.data.model.V2RayProtocol
import com.example.data.preferences.UserPreferencesRepository
import com.example.data.repository.ConfigRepository
import com.example.domain.parser.V2RayUriParser
import com.example.domain.ping.PingEngine
import com.example.domain.ping.pingFirstConfigOrder
import com.example.domain.ping.prioritizeActiveConfigs
import com.example.service.NoraRayVpnService
import com.example.service.PingBatchController
import com.example.service.PingBatchProgress
import com.example.service.VpnConnectionState
import com.example.service.VpnStateHolder
import com.example.ui.i18n.subscriptionResult
import com.example.ui.i18n.stringsForLanguage
import dagger.hilt.android.lifecycle.HiltViewModel
import dagger.hilt.android.qualifiers.ApplicationContext
import javax.inject.Inject
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.FlowPreview
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.debounce
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.flowOn
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext

@Immutable
data class MainUiState(
    val isInitialLoading: Boolean = true,
    val allConfigs: List<V2RayConfigEntity> = emptyList(),
    val subscriptions: List<SubscriptionEntity> = emptyList(),
    val filteredConfigs: List<V2RayConfigEntity> = emptyList(),
    val selectedConfig: V2RayConfigEntity? = null,
    val preferences: UserPreferences = UserPreferences(),
    val connectionState: VpnConnectionState = VpnConnectionState.Disconnected,
    val searchQuery: String = "",
    val selectedGroupId: Long? = null,
    val pingProgress: PingBatchProgress = PingBatchProgress(),
    val isImporting: Boolean = false,
    val refreshingSubId: Long? = null,
    val isRefreshingAllSubs: Boolean = false
)

sealed interface MainUiEvent {
    data class ShowMessage(val message: String) : MainUiEvent
    data class RequestVpnPermission(val configId: Long) : MainUiEvent
}

@OptIn(FlowPreview::class)
@HiltViewModel
class MainV2RayViewModel @Inject constructor(
    @ApplicationContext private val appContext: Context,
    private val configRepository: ConfigRepository,
    private val preferencesRepository: UserPreferencesRepository,
    private val parser: V2RayUriParser,
    private val pingEngine: PingEngine,
    private val pingBatch: PingBatchController,
    private val vpnStateHolder: VpnStateHolder
) : ViewModel() {

    companion object {
        const val GROUP_MANUAL_ID = -1L
    }

    private val searchQuery = MutableStateFlow("")
    private val selectedGroupId = MutableStateFlow<Long?>(null)
    private val pingProgress = pingBatch.progress
    private val isImporting = MutableStateFlow(false)
    private val refreshingSubId = MutableStateFlow<Long?>(null)
    private val isRefreshingAllSubs = MutableStateFlow(false)

    private val _events = MutableSharedFlow<MainUiEvent>()
    val events: SharedFlow<MainUiEvent> = _events.asSharedFlow()

    private var autoSearchJob: Job? = null
    private var pendingConnectConfigId: Long? = null

    init {
        testOnEntry()
        viewModelScope.launch {
            pingBatch.errors.collect { _events.emit(MainUiEvent.ShowMessage(currentStrings().probeUnavailable)) }
        }
        viewModelScope.launch {
            vpnStateHolder.errors.collect { err ->
                _events.emit(MainUiEvent.ShowMessage(err))
            }
        }
    }

    private data class FilterParams(
        val query: String,
        val groupId: Long?
    )

    private data class ComputedListState(
        val allConfigs: List<V2RayConfigEntity>,
        val subscriptions: List<SubscriptionEntity>,
        val filteredConfigs: List<V2RayConfigEntity>,
        val selectedConfig: V2RayConfigEntity?,
        val preferences: UserPreferences,
        val validGroupId: Long?
    )

    private data class ProgressControl(
        val progress: PingBatchProgress,
        val importing: Boolean,
        val refreshingSub: Long?,
        val refreshingAll: Boolean
    )

    private val debouncedSearchQuery = searchQuery
        .debounce { query -> if (query.isEmpty()) 0L else 150L }
        .distinctUntilChanged()

    private val filterParamsFlow = combine(
        debouncedSearchQuery,
        selectedGroupId
    ) { q, g ->
        FilterParams(q, g)
    }

    private val rankingBatchFlow = pingProgress.map { progress ->
        if (progress.isRunning) progress.startedAt to progress.targetIds
        else 0L to emptySet<Long>()
    }.distinctUntilChanged()

    private val connectedConfigIdFlow = vpnStateHolder.state.map { state ->
        (state as? VpnConnectionState.Connected)?.config?.id
    }.distinctUntilChanged()

    // Sort fresh metric batches away from the UI thread, independent of progress ticks.
    private val computedListFlow = combine(
        configRepository.allConfigs,
        configRepository.allSubscriptions,
        preferencesRepository.preferencesFlow,
        filterParamsFlow,
        combine(rankingBatchFlow, connectedConfigIdFlow, ::Pair)
    ) { configs, subs, prefs, params, (batch, connectedId) ->
        val (batchStart, testedIds) = batch
        val query = params.query.trim()
        val validGroupId = when {
            params.groupId == null -> null
            params.groupId == GROUP_MANUAL_ID -> GROUP_MANUAL_ID
            subs.any { it.id == params.groupId } -> params.groupId
            else -> null
        }

        val remainingOrder = if (prefs.autoSortByPing) {
            pingFirstConfigOrder(batchStart, testedIds)
        } else {
            compareBy<V2RayConfigEntity>({ !it.isPinned }, { -it.createdAt })
        }
        val filtered = configs
            .filter { config ->
                val matchesGroup = when (validGroupId) {
                    null -> true
                    GROUP_MANUAL_ID -> config.subscriptionId == null
                    else -> config.subscriptionId == validGroupId
                }
                val matchesQuery = query.isEmpty() ||
                    config.remark.contains(query, ignoreCase = true) ||
                    config.host.contains(query, ignoreCase = true) ||
                    config.protocol.contains(query, ignoreCase = true) ||
                    (config.countryCode?.contains(query, ignoreCase = true) == true)
                matchesGroup && matchesQuery
            }
            .sortedWith(prioritizeActiveConfigs(connectedId, prefs.selectedConfigId, remainingOrder))

        val selected = configs.firstOrNull { it.id == prefs.selectedConfigId }
            ?: filtered.firstOrNull()
            ?: configs.firstOrNull()

        ComputedListState(
            allConfigs = configs,
            subscriptions = subs,
            filteredConfigs = filtered,
            selectedConfig = selected,
            preferences = prefs,
            validGroupId = validGroupId
        )
    }.flowOn(Dispatchers.Default)

    private val progressControlFlow = combine(
        pingProgress,
        isImporting,
        refreshingSubId,
        isRefreshingAllSubs
    ) { prog, imp, ref, refAll ->
        ProgressControl(prog, imp, ref, refAll)
    }

    private val displayedConnectionFlow = vpnStateHolder.state.map { state ->
        if (state is VpnConnectionState.Connected) {
            state.copy(activeLatencyMs = null, activeJitterMs = null, healthRevision = 0)
        } else state
    }.distinctUntilChanged()

    // O(1) lightweight UI state assembly — status ticks & typing NEVER re-sort the 2,000-item list!
    val uiState: StateFlow<MainUiState> = combine(
        computedListFlow,
        displayedConnectionFlow,
        searchQuery,
        progressControlFlow
    ) { computed, connState, rawQuery, status ->
        MainUiState(
            isInitialLoading = false,
            allConfigs = computed.allConfigs,
            subscriptions = computed.subscriptions,
            filteredConfigs = computed.filteredConfigs,
            selectedConfig = computed.selectedConfig,
            preferences = computed.preferences,
            connectionState = connState,
            searchQuery = rawQuery,
            selectedGroupId = computed.validGroupId,
            pingProgress = status.progress,
            isImporting = status.importing,
            refreshingSubId = status.refreshingSub,
            isRefreshingAllSubs = status.refreshingAll
        )
    }.stateIn(
        scope = viewModelScope,
        started = SharingStarted.WhileSubscribed(5000L),
        initialValue = MainUiState()
    )

    private fun currentStrings() = stringsForLanguage(uiState.value.preferences.language)

    fun updateSearchQuery(query: String) {
        searchQuery.value = query
    }

    private var subscriptionTrafficJob: Job? = null

    suspend fun refreshVisibleTraffic(id: Long) {
        uiState.value.subscriptions.firstOrNull { it.id == id }?.let {
            configRepository.loadMissingSubscriptionTraffic(it)
        }
    }

    fun loadMissingSubscriptionTraffic() {
        if (subscriptionTrafficJob?.isActive == true) return
        val missing = uiState.value.subscriptions
        if (missing.isEmpty()) return
        subscriptionTrafficJob = viewModelScope.launch {
            val slots = Semaphore(4)
            missing.map { sub ->
                async { slots.withPermit { configRepository.loadMissingSubscriptionTraffic(sub) } }
            }.awaitAll()
        }
    }

    fun selectGroupFilter(groupId: Long?) {
        selectedGroupId.value = groupId
    }

    fun togglePinConfig(config: V2RayConfigEntity) {
        viewModelScope.launch {
            val newPinned = !config.isPinned
            configRepository.setPinned(config.id, newPinned)
            _events.emit(
                MainUiEvent.ShowMessage(
                    if (newPinned) currentStrings().msgPinned else currentStrings().msgUnpinned
                )
            )
        }
    }

    fun selectConfig(configId: Long) {
        autoSearchJob?.cancel()
        viewModelScope.launch {
            preferencesRepository.setSelectedConfigId(configId)
            val state = vpnStateHolder.state.value
            val currentActiveId = when (state) {
                is VpnConnectionState.Connected -> state.config.id
                is VpnConnectionState.Connecting -> state.config.id
                else -> null
            }
            if (currentActiveId != null && currentActiveId != configId) {
                NoraRayVpnService.switchConfig(appContext, configId)
            }
        }
    }

    fun smartImportFromText(rawText: String, onDone: () -> Unit = {}) {
        if (isImporting.value) {
            emitMessage(currentStrings().alreadyImporting)
            return
        }
        isImporting.value = true
        viewModelScope.launch {
            val strings = currentStrings()
            val summary = try {
                configRepository.smartImport(rawText)
            } finally {
                isImporting.value = false
            }

            if (summary.addedConfigs.isEmpty() && summary.duplicateCount == 0 && summary.importedSubscriptionCount == 0) {
                val msg = if (summary.failedSubscriptionCount > 0) {
                    strings.msgSubFailed("HTTP / Network")
                } else {
                    strings.msgNoValidConfigs
                }
                _events.emit(MainUiEvent.ShowMessage(msg))
                return@launch
            }

            _events.emit(
                MainUiEvent.ShowMessage(
                    if (summary.importedSubscriptionCount > 0) {
                        strings.subscriptionResult(summary)
                    } else strings.msgSmartImported(
                        summary.addedConfigs.size,
                        summary.importedSubscriptionCount,
                        summary.duplicateCount
                    )
                )
            )

            if (uiState.value.preferences.selectedConfigId == null && summary.addedConfigs.isNotEmpty()) {
                preferencesRepository.setSelectedConfigId(summary.addedConfigs.first().id)
            }

            onDone()


        }
    }

    fun loadPreviewTestSuite(onDone: () -> Unit = {}) {
        if (isImporting.value) {
            emitMessage(currentStrings().alreadyImporting)
            return
        }
        isImporting.value = true
        viewModelScope.launch {
            val loaded = try {
                configRepository.loadPreviewTestSuite()
            } finally {
                isImporting.value = false
            }

            if (loaded.isNotEmpty()) {
                if (uiState.value.preferences.selectedConfigId == null) {
                    preferencesRepository.setSelectedConfigId(loaded.first().id)
                }
                _events.emit(MainUiEvent.ShowMessage(currentStrings().msgPreviewLoaded(loaded.size)))
                onDone()
                runRealDelayBatch(loaded)
            }
        }
    }

    fun refreshSubscription(sub: SubscriptionEntity) {
        viewModelScope.launch {
            val strings = currentStrings()
            refreshingSubId.value = sub.id
            val result = configRepository.fetchAndImportSubscription(sub.name, sub.url)
            refreshingSubId.value = null
            result.onSuccess { summary ->
                _events.emit(MainUiEvent.ShowMessage(strings.subscriptionResult(summary)))

            }.onFailure { err ->
                _events.emit(MainUiEvent.ShowMessage(strings.msgSubFailed(err.message ?: "Error")))
            }
        }
    }

    fun refreshAllSubscriptions() {
        syncAllSubscriptionsAndConfigs()
    }

    /**
     * Fast, bug-free one-tap full sync:
     * 1. Cancels any stale ping batch cleanly.
     * 2. Refreshes all subscriptions concurrently (max 4 parallel) with per-sub error isolation.
     * 3. Immediately runs a fresh stability/Real Delay test on all configs (or current group).
     */
    fun syncAllSubscriptionsAndConfigs() {
        if (isRefreshingAllSubs.value) return
        viewModelScope.launch {
            val strings = currentStrings()
            val subs = uiState.value.subscriptions

            // Stop any stale batch ping so results stay consistent
            cancelPingTests()

            if (subs.isEmpty()) {
                val all = configRepository.getAllConfigsOnce()
                if (all.isEmpty()) {
                    _events.emit(MainUiEvent.ShowMessage(strings.msgSelectConfigFirst))
                } else {
                    runRealDelayBatch(all)
                }
                return@launch
            }

            isRefreshingAllSubs.value = true
            var updatedSubs = 0
            var totalConfigsUpdated = 0
            var singleSummary: com.example.data.repository.ImportSummary? = null

            try {
                val semaphore = Semaphore(4)
                val results = coroutineScope {
                    subs.map { sub ->
                        async {
                            semaphore.withPermit {
                                configRepository.fetchAndImportSubscription(sub.name, sub.url)
                            }
                        }
                    }.awaitAll()
                }

                results.forEach { res ->
                    res.onSuccess { summary ->
                        updatedSubs++
                        totalConfigsUpdated += summary.addedConfigs.size
                        if (subs.size == 1) singleSummary = summary
                    }
                }
            } finally {
                refreshingSubId.value = null
                isRefreshingAllSubs.value = false
            }

            if (updatedSubs > 0) {
                val message = singleSummary?.let { strings.subscriptionResult(it) }
                    ?: strings.msgAllSubsUpdated(updatedSubs, totalConfigsUpdated)
                _events.emit(MainUiEvent.ShowMessage(message))
            } else {
                _events.emit(MainUiEvent.ShowMessage(strings.msgSubFailed("Network")))
            }

            // Refresh live Real Delay & stability for all visible configs after sync
            val currentTargets = when (val grp = uiState.value.selectedGroupId) {
                null -> configRepository.getAllConfigsOnce()
                GROUP_MANUAL_ID -> configRepository.getManualConfigsOnce()
                else -> configRepository.getConfigsBySubscriptionOnce(grp)
            }
            if (currentTargets.isNotEmpty()) {
                runRealDelayBatch(currentTargets)
            }
        }
    }

    fun deleteSubscription(subscriptionId: Long) {
        viewModelScope.launch {
            val currentConn = vpnStateHolder.state.value
            if (currentConn is VpnConnectionState.Connected && currentConn.config.subscriptionId == subscriptionId) {
                disconnectVpn()
            }
            configRepository.deleteSubscription(subscriptionId)
            if (selectedGroupId.value == subscriptionId) {
                selectedGroupId.value = null
            }
            _events.emit(MainUiEvent.ShowMessage(currentStrings().msgDeletedConfig))
        }
    }

    fun saveManualConfig(
        existingId: Long = 0L,
        remark: String,
        protocol: V2RayProtocol,
        host: String,
        portText: String,
        credential: String,
        network: String,
        security: String,
        sni: String,
        path: String,
        onDone: () -> Unit = {}
    ) {
        viewModelScope.launch {
            val strings = currentStrings()
            val port = portText.trim().toIntOrNull()
            if (port == null || port !in 1..65535) {
                _events.emit(MainUiEvent.ShowMessage(strings.msgManualInvalid))
                return@launch
            }

            val built = parser.buildManualConfig(
                existingId = existingId,
                remark = remark,
                protocol = protocol,
                host = host,
                port = port,
                credential = credential,
                network = network,
                security = security,
                sni = sni,
                path = path
            )
            if (built == null) {
                _events.emit(MainUiEvent.ShowMessage(strings.msgManualInvalid))
                return@launch
            }

            val saved = configRepository.saveOrUpdateConfig(built)
            if (uiState.value.preferences.selectedConfigId == null) {
                preferencesRepository.setSelectedConfigId(saved.id)
            }
            _events.emit(MainUiEvent.ShowMessage(strings.msgSavedConfig))
            onDone()


        }
    }

    fun deleteConfig(configId: Long) {
        viewModelScope.launch {
            val currentConn = vpnStateHolder.state.value
            if (currentConn is VpnConnectionState.Connected && currentConn.config.id == configId) {
                disconnectVpn()
            }
            configRepository.deleteConfig(configId)
            if (uiState.value.preferences.selectedConfigId == configId) {
                preferencesRepository.setSelectedConfigId(null)
            }
            _events.emit(MainUiEvent.ShowMessage(currentStrings().msgDeletedConfig))
        }
    }

    private fun testOnEntry() {
        viewModelScope.launch {
            if (!preferencesRepository.preferencesFlow.first().autoPingOnImport || pingProgress.value.isRunning) return@launch
            val all = configRepository.getAllConfigsOnce()
            if (all.isNotEmpty() && !pingProgress.value.isRunning) runRealDelayBatch(all)
        }
    }

    fun testRealDelayForCurrentView() {
        testRealDelayForGroup(uiState.value.selectedGroupId)
    }

    fun testRealDelayForGroup(groupId: Long? = null) {
        viewModelScope.launch {
            val targets = when (groupId) {
                null -> configRepository.getAllConfigsOnce()
                GROUP_MANUAL_ID -> configRepository.getManualConfigsOnce()
                else -> configRepository.getConfigsBySubscriptionOnce(groupId)
            }
            if (targets.isEmpty()) {
                _events.emit(MainUiEvent.ShowMessage(currentStrings().msgSelectConfigFirst))
                return@launch
            }
            runRealDelayBatch(targets)
        }
    }

    fun cancelPingTests() = pingBatch.cancel()

    fun testSingleConfig(config: V2RayConfigEntity) {
        runRealDelayBatch(listOf(config))
    }

    private fun runRealDelayBatch(targets: List<V2RayConfigEntity>) {
        pingBatch.start(targets, uiState.value.preferences.pingTimeoutMs)
    }

    fun connectOrDisconnectPrimary() {
        autoSearchJob?.cancel()
        val state = vpnStateHolder.state.value
        if (state is VpnConnectionState.Connected || state is VpnConnectionState.Connecting) {
            disconnectVpn()
            return
        }

        val target = uiState.value.selectedConfig
        if (target == null) {
            viewModelScope.launch {
                _events.emit(MainUiEvent.ShowMessage(currentStrings().msgSelectConfigFirst))
            }
            return
        }

        pendingConnectConfigId = target.id
        viewModelScope.launch {
            _events.emit(MainUiEvent.RequestVpnPermission(target.id))
        }
    }

    fun connectFastestConfig() {
        autoSearchJob?.cancel()
        viewModelScope.launch {
            val all = uiState.value.allConfigs
            if (all.isEmpty()) {
                _events.emit(MainUiEvent.ShowMessage(currentStrings().msgSelectConfigFirst))
                return@launch
            }

            val best = all
                .filter { it.isReachable && it.transferMs != -1 }
                .minByOrNull { it.latencyMs ?: Int.MAX_VALUE }

            if (best == null) {
                _events.emit(MainUiEvent.ShowMessage(currentStrings().msgNoReachableFastest))
                runRealDelayBatch(all)
                return@launch
            }

            preferencesRepository.setSelectedConfigId(best.id)
            pendingConnectConfigId = best.id
            _events.emit(MainUiEvent.RequestVpnPermission(best.id))
        }
    }

    fun toggleAutoConnect() {
        viewModelScope.launch {
            val strings = currentStrings()
            val newEnabled = preferencesRepository.toggleAutoConnect()

            autoSearchJob?.cancel()
            if (!newEnabled) {
                _events.emit(MainUiEvent.ShowMessage(strings.msgAutoConnectDisabled))
                return@launch
            }

            _events.emit(MainUiEvent.ShowMessage(strings.msgAutoConnectEnabled))

            val connState = vpnStateHolder.state.value
            if (connState is VpnConnectionState.Disconnected || connState is VpnConnectionState.Error) {
                val pool = uiState.value.filteredConfigs.ifEmpty { uiState.value.allConfigs }
                if (pool.isEmpty()) return@launch

                autoSearchJob = viewModelScope.launch {
                    val working = pingEngine.findVerifiedConfig(pool, uiState.value.preferences.pingTimeoutMs) {
                        vpnStateHolder.state.value === connState
                    }
                    if (vpnStateHolder.state.value !== connState) return@launch
                    if (working == null) {
                        _events.emit(MainUiEvent.ShowMessage(strings.msgAutoConnectNoWorking))
                    } else {
                        configRepository.saveProbe(working.first.id, working.second)
                        if (vpnStateHolder.state.value === connState) requestConnectById(working.first.id)
                    }
                }
            }
        }
    }

    fun requestConnectById(configId: Long) {
        viewModelScope.launch {
            preferencesRepository.setSelectedConfigId(configId)
            pendingConnectConfigId = configId
            _events.emit(MainUiEvent.RequestVpnPermission(configId))
        }
    }

    fun onVpnPermissionResult(granted: Boolean, configIdOverride: Long? = null) {
        val targetId = configIdOverride ?: pendingConnectConfigId ?: uiState.value.selectedConfig?.id
        pendingConnectConfigId = null
        if (!granted) {
            viewModelScope.launch {
                _events.emit(MainUiEvent.ShowMessage(currentStrings().msgVpnPermissionDenied))
            }
            return
        }
        if (targetId != null) startVpnServiceInternal(targetId)
    }

    private fun startVpnServiceInternal(configId: Long) {
        NoraRayVpnService.startConnect(appContext, configId)
    }

    fun disconnectVpn() {
        autoSearchJob?.cancel()
        NoraRayVpnService.stopVpn(appContext)
    }

    fun emitMessage(message: String) {
        viewModelScope.launch {
            _events.emit(MainUiEvent.ShowMessage(message))
        }
    }
}
