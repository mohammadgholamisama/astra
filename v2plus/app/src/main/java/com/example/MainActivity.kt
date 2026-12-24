package com.example

import android.content.Context
import android.Manifest
import androidx.lifecycle.repeatOnLifecycle
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.net.VpnService
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLayoutDirection
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.unit.LayoutDirection
import androidx.core.content.ContextCompat
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.rememberNavController
import com.example.service.hasUnrestrictedBatteryAccess
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.AppLanguage
import com.example.data.model.ConnectionMode
import com.example.ui.components.ImportConfigSheet
import com.example.ui.components.QrCodeDialog
import com.example.ui.components.QrScannerDialog
import com.example.ui.components.QrSharePayload
import com.example.ui.components.SubscriptionsSheet
import com.example.ui.i18n.LocalAppStrings
import com.example.ui.i18n.stringsForLanguage
import com.example.ui.screens.ConfigsScreen
import com.example.ui.screens.SettingsScreen
import com.example.ui.theme.NoraRayTheme
import com.example.ui.viewmodel.MainUiEvent
import com.example.ui.viewmodel.MainV2RayViewModel
import com.example.ui.viewmodel.SettingsViewModel
import dagger.hilt.android.AndroidEntryPoint
import kotlinx.coroutines.flow.collectLatest

object Routes {
    const val CONFIGS = "configs"
    const val SETTINGS = "settings"
}

@AndroidEntryPoint
class MainActivity : ComponentActivity() {
    companion object {
        const val EXTRA_AUTO_CONNECT_CONFIG_ID = "extra_auto_connect_config_id"
    }

    @javax.inject.Inject lateinit var reporter: com.example.data.repository.SubscriptionQualityReporter
    private var pendingAutoConnectConfigId by mutableStateOf<Long?>(null)
    private var isBatteryUnrestricted by mutableStateOf(false)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        extractAutoConnectIntent(intent)
        refreshBatteryState()
        runCatching { enableEdgeToEdge() }
        setContent {
            NoraRayRoot(
                reporter = reporter,
                autoConnectConfigId = pendingAutoConnectConfigId,
                onAutoConnectConsumed = { pendingAutoConnectConfigId = null },
                isBatteryUnrestricted = isBatteryUnrestricted,
                onRequestBatteryUnrestricted = { launchBatteryOptimizationDialog() },
                onOpenApnSimSettings = ::openApnAndSimSettings
            )
        }
    }

    override fun onResume() {
        super.onResume()
        refreshBatteryState()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        extractAutoConnectIntent(intent)
    }

    private fun refreshBatteryState() {
        isBatteryUnrestricted = hasUnrestrictedBatteryAccess()
    }

    private fun launchBatteryOptimizationDialog(): Boolean {
        if (isFinishing || isDestroyed) return false
        refreshBatteryState()
        if (isBatteryUnrestricted) return false

        return runCatching {
            startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
        }.isSuccess
    }

    private fun openApnAndSimSettings() {
        val candidates = listOf(
            Intent(Settings.ACTION_APN_SETTINGS),
            Intent(Settings.ACTION_DATA_ROAMING_SETTINGS),
            Intent(Settings.ACTION_NETWORK_OPERATOR_SETTINGS),
            Intent(Settings.ACTION_WIRELESS_SETTINGS)
        )
        for (candidate in candidates) {
            val launched = runCatching {
                startActivity(candidate)
                true
            }.getOrDefault(false)
            if (launched) return
        }
    }

    private fun extractAutoConnectIntent(intent: Intent?) {
        val configId = intent?.getLongExtra(EXTRA_AUTO_CONNECT_CONFIG_ID, -1L) ?: -1L
        if (configId > 0L) {
            pendingAutoConnectConfigId = configId
            intent?.removeExtra(EXTRA_AUTO_CONNECT_CONFIG_ID)
        }
    }
}

@Composable
fun NoraRayRoot(
    reporter: com.example.data.repository.SubscriptionQualityReporter,
    autoConnectConfigId: Long? = null,
    onAutoConnectConsumed: () -> Unit = {},
    isBatteryUnrestricted: Boolean = false,
    onRequestBatteryUnrestricted: () -> Unit = {},
    onOpenApnSimSettings: () -> Unit = {},
    mainViewModel: MainV2RayViewModel = hiltViewModel(),
    settingsViewModel: SettingsViewModel = hiltViewModel()
) {
    val mainState by mainViewModel.uiState.collectAsStateWithLifecycle()
    val settingsState by settingsViewModel.uiState.collectAsStateWithLifecycle()

    val lifecycleOwner = androidx.lifecycle.compose.LocalLifecycleOwner.current
    LaunchedEffect(mainState.selectedGroupId, mainState.subscriptions.isEmpty()) {
        val id = mainState.selectedGroupId ?: return@LaunchedEffect
        if (id <= 0 || mainState.subscriptions.isEmpty()) return@LaunchedEffect
        lifecycleOwner.lifecycle.repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.RESUMED) {
            while (true) {
                mainViewModel.refreshVisibleTraffic(id)
                kotlinx.coroutines.delay(60_000)
            }
        }
    }

    val prefs = mainState.preferences
    val strings = remember(prefs.language) { stringsForLanguage(prefs.language) }
    val layoutDirection = if (prefs.language.isRtl) LayoutDirection.Rtl else LayoutDirection.Ltr

    val context = LocalContext.current
    val clipboard = LocalClipboardManager.current
    val snackbarHostState = remember { SnackbarHostState() }
    val navController = rememberNavController()

    var showImportSheet by remember { mutableStateOf(false) }
    var showSubscriptionsSheet by remember { mutableStateOf(false) }
    var showQrScanner by remember { mutableStateOf(false) }
    var qrSharePayload by remember { mutableStateOf<QrSharePayload?>(null) }
    var editingConfig by remember { mutableStateOf<V2RayConfigEntity?>(null) }
    var pendingPermissionConfigId by rememberSaveable { mutableStateOf<Long?>(null) }

    val setup = remember { context.getSharedPreferences("app_setup", Context.MODE_PRIVATE) }
    var disclosureId by rememberSaveable { mutableStateOf<Long?>(null) }
    var reporting by remember { mutableStateOf(reporter.allowed) }
    var askQuality by rememberSaveable { mutableStateOf(!reporter.decided) }
    var showPolicy by rememberSaveable { mutableStateOf(false) }
    val privacy = remember(prefs.language) { privacyText(prefs.language) }

    val vpnPermissionLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.StartActivityForResult()
    ) { result ->
        val granted = result.resultCode == Activity.RESULT_OK
        mainViewModel.onVpnPermissionResult(granted, pendingPermissionConfigId)
        pendingPermissionConfigId = null
    }

    val notificationPermissionLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestPermission()
    ) { _ ->
        val cfgId = pendingPermissionConfigId
        if (cfgId != null) {
            val needsVpn = mainState.preferences.connectionMode == ConnectionMode.TUN_AND_PROXY
            val prepareIntent = if (needsVpn) VpnService.prepare(context) else null
            if (prepareIntent != null) {
                vpnPermissionLauncher.launch(prepareIntent)
            } else {
                mainViewModel.onVpnPermissionResult(true, cfgId)
                pendingPermissionConfigId = null
            }
        }
    }

    fun requestConnectionPermissions(configId: Long) {
        pendingPermissionConfigId = configId
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        } else {
            val needsVpn = mainState.preferences.connectionMode == ConnectionMode.TUN_AND_PROXY
            val prepareIntent = if (needsVpn) VpnService.prepare(context) else null
            if (prepareIntent != null) {
                vpnPermissionLauncher.launch(prepareIntent)
            } else {
                mainViewModel.onVpnPermissionResult(true, configId)
                pendingPermissionConfigId = null
            }
        }
    }

    LaunchedEffect(Unit) {
        mainViewModel.events.collectLatest { event ->
            when (event) {
                is MainUiEvent.ShowMessage -> snackbarHostState.showSnackbar(event.message)
                is MainUiEvent.RequestVpnPermission -> {
                    if (setup.getBoolean("tunnel_notice_v1", false)) requestConnectionPermissions(event.configId)
                    else disclosureId = event.configId
                }
            }
        }
    }

    LaunchedEffect(autoConnectConfigId) {
        if (autoConnectConfigId != null) {
            mainViewModel.requestConnectById(autoConnectConfigId)
            onAutoConnectConsumed()
        }
    }

    LaunchedEffect(Unit) {
        settingsViewModel.messages.collectLatest { msg ->
            snackbarHostState.showSnackbar(msg)
        }
    }

    fun handleQuickSmartClipboard() {
        if (mainState.isImporting) {
            mainViewModel.emitMessage(strings.alreadyImporting)
            return
        }
        val clip = clipboard.getText()?.text.orEmpty()
        if (clip.isBlank()) {
            mainViewModel.emitMessage(strings.clipboardEmpty)
        } else {
            mainViewModel.smartImportFromText(clip)
        }
    }

    NoraRayTheme(
        themeMode = prefs.themeMode,
        usePersianArabicFont = prefs.language.isRtl
    ) {
        CompositionLocalProvider(
            LocalLayoutDirection provides layoutDirection,
            LocalAppStrings provides strings
        ) {
            when {
                showPolicy -> PrivacyDialog(privacy.policyTitle, privacy.policy, privacy.ok, { showPolicy = false })
                askQuality -> {
                    fun decide(enabled: Boolean) {
                        reporter.setConsent(enabled)
                        reporting = reporter.allowed
                        askQuality = false
                    }
                    PrivacyDialog(privacy.qualityTitle, privacy.quality, privacy.accept, { decide(true) },
                        privacy.decline, { decide(false) }, privacy.policyTitle, { showPolicy = true })
                }
                disclosureId != null -> {
                    val id = requireNotNull(disclosureId)
                    PrivacyDialog(privacy.vpnTitle, privacy.vpn, privacy.accept, {
                        setup.edit().putBoolean("tunnel_notice_v1", true).apply()
                        disclosureId = null
                        requestConnectionPermissions(id)
                    }, privacy.cancel, {
                        disclosureId = null
                        mainViewModel.onVpnPermissionResult(false, id)
                    })
                }
            }
            Scaffold(
                containerColor = MaterialTheme.colorScheme.background,
                contentWindowInsets = WindowInsets.safeDrawing,
                snackbarHost = { SnackbarHost(hostState = snackbarHostState) }
            ) { innerPadding ->
                Box(
                    modifier = Modifier
                        .fillMaxSize()
                        .padding(innerPadding)
                ) {
                    NavHost(
                        navController = navController,
                        startDestination = Routes.CONFIGS,
                        modifier = Modifier.fillMaxSize()
                    ) {
                        composable(Routes.CONFIGS) {
                            ConfigsScreen(
                                uiState = mainState,
                                onSearchChange = mainViewModel::updateSearchQuery,
                                onTestCurrentGroup = mainViewModel::testRealDelayForCurrentView,
                                onStopPingTests = mainViewModel::cancelPingTests,
                                onSyncAll = mainViewModel::syncAllSubscriptionsAndConfigs,
                                onToggleAutoConnect = mainViewModel::toggleAutoConnect,
                                onSelectConfig = mainViewModel::selectConfig,
                                onTestSinglePing = mainViewModel::testSingleConfig,
                                onTogglePin = mainViewModel::togglePinConfig,
                                onShowConfigQr = { cfg ->
                                    qrSharePayload = QrSharePayload(
                                        title = cfg.remark,
                                        subtitle = "${cfg.protocolEnum.displayName} · ${cfg.host}:${cfg.port}",
                                        content = cfg.rawUri
                                    )
                                },
                                onCopyUri = { cfg ->
                                    clipboard.setText(AnnotatedString(cfg.rawUri))
                                    mainViewModel.emitMessage(strings.copiedToClipboard)
                                },
                                onEditConfig = { cfg ->
                                    editingConfig = cfg
                                    showImportSheet = true
                                },
                                onDeleteConfig = mainViewModel::deleteConfig,
                                onToggleConnect = mainViewModel::connectOrDisconnectPrimary,
                                onQuickPasteClipboard = ::handleQuickSmartClipboard,
                                onOpenQrScanner = { showQrScanner = true },
                                onOpenSubscriptions = {
                                    showSubscriptionsSheet = true
                                    mainViewModel.loadMissingSubscriptionTraffic()
                                },
                                onLoadPreviewSamples = { mainViewModel.loadPreviewTestSuite() },
                                onOpenImport = {
                                    editingConfig = null
                                    showImportSheet = true
                                },
                                onOpenSettings = {
                                    navController.navigate(Routes.SETTINGS) {
                                        launchSingleTop = true
                                    }
                                }
                            )
                        }

                        composable(Routes.SETTINGS) {
                            SettingsScreen(
                                reporting = reporting,
                                onReporting = { enable ->
                                    if (enable) askQuality = true
                                    else {
                                        reporter.setConsent(false)
                                        reporting = false
                                    }
                                },
                                onPrivacy = { showPolicy = true },
                                uiState = settingsState,
                                isBatteryUnrestricted = isBatteryUnrestricted,
                                onSelectLanguage = settingsViewModel::setLanguage,
                                onSelectTheme = settingsViewModel::setThemeMode,
                                onSelectConnectionMode = settingsViewModel::setConnectionMode,
                                onToggleExcludedApp = settingsViewModel::toggleExcludedApp,
                                onClearExcludedApps = settingsViewModel::clearExcludedApps,
                                onOpenApnSimSettings = onOpenApnSimSettings,
                                onRequestBatteryUnrestricted = onRequestBatteryUnrestricted,
                                onToggleAutoPing = settingsViewModel::setAutoPingOnImport,
                                onToggleAutoSort = settingsViewModel::setAutoSortByPing,
                                onChangePingTimeout = settingsViewModel::setPingTimeoutMs,
                                onRefreshSubscription = settingsViewModel::refreshSubscription,
                                onDeleteSubscription = settingsViewModel::deleteSubscription,
                                onCleanUnreachable = settingsViewModel::cleanUnreachableConfigs,
                                onNavigateBack = { navController.popBackStack() }
                            )
                        }
                    }

                    if (showImportSheet) {
                        ImportConfigSheet(
                            editingConfig = editingConfig,
                            isImporting = mainState.isImporting,
                            onDismiss = {
                                showImportSheet = false
                                editingConfig = null
                            },
                            onSmartImport = { text ->
                                mainViewModel.smartImportFromText(text) {
                                    showImportSheet = false
                                }
                            },
                            onOpenQrScanner = {
                                showImportSheet = false
                                showQrScanner = true
                            },
                            onLoadPreviewSamples = {
                                mainViewModel.loadPreviewTestSuite {
                                    showImportSheet = false
                                }
                            },
                            onSaveManual = { id, remark, proto, host, port, cred, net, sec, sni, path ->
                                mainViewModel.saveManualConfig(
                                    existingId = id,
                                    remark = remark,
                                    protocol = proto,
                                    host = host,
                                    portText = port,
                                    credential = cred,
                                    network = net,
                                    security = sec,
                                    sni = sni,
                                    path = path
                                ) {
                                    showImportSheet = false
                                    editingConfig = null
                                }
                            },
                            onClipboardEmpty = {
                                mainViewModel.emitMessage(strings.clipboardEmpty)
                            }
                        )
                    }

                    if (showSubscriptionsSheet) {
                        SubscriptionsSheet(
                            subscriptions = mainState.subscriptions,
                            totalConfigsCount = mainState.allConfigs.size,
                            manualConfigsCount = mainState.allConfigs.count { it.subscriptionId == null },
                            selectedGroupId = mainState.selectedGroupId,
                            refreshingSubId = mainState.refreshingSubId,
                            isRefreshingAll = mainState.isRefreshingAllSubs,
                            onSelectGroup = mainViewModel::selectGroupFilter,
                            onRefreshSubscription = mainViewModel::refreshSubscription,
                            onRefreshAllSubscriptions = mainViewModel::refreshAllSubscriptions,
                            onShowSubQr = { sub ->
                                showSubscriptionsSheet = false
                                qrSharePayload = QrSharePayload(
                                    title = sub.name,
                                    subtitle = strings.serversCount(sub.configCount),
                                    content = sub.url
                                )
                            },
                            onDeleteSubscription = mainViewModel::deleteSubscription,
                            onOpenImport = {
                                editingConfig = null
                                showImportSheet = true
                            },
                            onDismiss = { showSubscriptionsSheet = false }
                        )
                    }

                    val activeQr = qrSharePayload
                    if (activeQr != null) {
                        QrCodeDialog(
                            payload = activeQr,
                            onCopyContent = { content ->
                                clipboard.setText(AnnotatedString(content))
                                mainViewModel.emitMessage(strings.copiedToClipboard)
                            },
                            onDismiss = { qrSharePayload = null }
                        )
                    }

                    if (showQrScanner) {
                        QrScannerDialog(
                            onQrScanned = { scanned ->
                                showQrScanner = false
                                mainViewModel.smartImportFromText(scanned)
                            },
                            onError = { err ->
                                mainViewModel.emitMessage(err)
                            },
                            onDismiss = { showQrScanner = false }
                        )
                    }
                }
            }
        }
    }
}
