package com.example.ui.screens

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Settings
import androidx.compose.material.icons.rounded.Add
import androidx.compose.material.icons.rounded.Bolt
import androidx.compose.material.icons.rounded.Close
import androidx.compose.material.icons.rounded.ContentPaste
import androidx.compose.material.icons.rounded.FolderCopy
import androidx.compose.material.icons.rounded.KeyboardArrowDown
import androidx.compose.material.icons.rounded.QrCodeScanner
import androidx.compose.material.icons.rounded.Science
import androidx.compose.material.icons.rounded.Search
import androidx.compose.material.icons.rounded.Speed
import androidx.compose.material.icons.rounded.Stop
import androidx.compose.material.icons.rounded.Sync
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.FilledTonalIconButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.IconButtonDefaults
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.data.local.entity.V2RayConfigEntity
import com.example.domain.parser.subscriptionNoticesForDisplay
import com.example.service.VpnConnectionState
import com.example.ui.components.SubscriptionPurchaseBar
import com.example.ui.components.SubscriptionTrafficBar
import com.example.ui.components.ConfigItemCard
import com.example.ui.components.ConnectionBottomBar
import com.example.ui.i18n.LocalAppStrings
import com.example.ui.theme.JetBrainsMonoFontFamily
import com.example.ui.theme.LocalExtendedColors
import com.example.ui.viewmodel.MainUiState
import com.example.ui.viewmodel.MainV2RayViewModel

@Composable
fun ConfigsScreen(
    uiState: MainUiState,
    onSearchChange: (String) -> Unit,
    onTestCurrentGroup: () -> Unit,
    onStopPingTests: () -> Unit,
    onSyncAll: () -> Unit,
    onToggleAutoConnect: () -> Unit,
    onSelectConfig: (Long) -> Unit,
    onTestSinglePing: (V2RayConfigEntity) -> Unit,
    onTogglePin: (V2RayConfigEntity) -> Unit,
    onShowConfigQr: (V2RayConfigEntity) -> Unit,
    onCopyUri: (V2RayConfigEntity) -> Unit,
    onEditConfig: (V2RayConfigEntity) -> Unit,
    onDeleteConfig: (Long) -> Unit,
    onToggleConnect: () -> Unit,
    onQuickPasteClipboard: () -> Unit,
    onOpenQrScanner: () -> Unit,
    onOpenSubscriptions: () -> Unit,
    onLoadPreviewSamples: () -> Unit,
    onOpenImport: () -> Unit,
    onOpenSettings: () -> Unit,
    modifier: Modifier = Modifier
) {
    val strings = LocalAppStrings.current
    val colorScheme = MaterialTheme.colorScheme
    val extended = LocalExtendedColors.current
    val listState = rememberLazyListState()
    var pendingSelectionId by remember(uiState.selectedGroupId, uiState.searchQuery) {
        mutableStateOf<Long?>(null)
    }
    var previousFirstId by remember(uiState.selectedGroupId, uiState.searchQuery) {
        mutableStateOf<Long?>(null)
    }
    val selectionApplied = pendingSelectionId != null &&
        pendingSelectionId == uiState.preferences.selectedConfigId
    val visibleConfigs = uiState.filteredConfigs
    val firstId = visibleConfigs.firstOrNull()?.id
    SideEffect {
        val wasAtTop = listState.firstVisibleItemIndex == 0 &&
            listState.firstVisibleItemScrollOffset == 0 && !listState.isScrollInProgress
        if (selectionApplied || (wasAtTop && previousFirstId != null && previousFirstId != firstId)) {
            listState.requestScrollToItem(0)
        }
        if (selectionApplied) pendingSelectionId = null
        if (previousFirstId != firstId) previousFirstId = firstId
    }

    val connectedConfigId = (uiState.connectionState as? VpnConnectionState.Connected)?.config?.id
    var isSearchOpen by remember { mutableStateOf(false) }
    val searchFocusRequester = remember { FocusRequester() }

    LaunchedEffect(isSearchOpen) {
        if (isSearchOpen) {
            runCatching { searchFocusRequester.requestFocus() }
        }
    }

    val activeBarConfig = when (val state = uiState.connectionState) {
        is VpnConnectionState.Connected -> uiState.allConfigs.firstOrNull { it.id == state.config.id } ?: state.config
        is VpnConnectionState.Connecting -> uiState.allConfigs.firstOrNull { it.id == state.config.id } ?: state.config
        else -> uiState.selectedConfig
    }

    val activeCategoryTitle = when (val groupId = uiState.selectedGroupId) {
        null -> strings.allConfigsFilter
        MainV2RayViewModel.GROUP_MANUAL_ID -> strings.directConfigsFilter
        else -> uiState.subscriptions.firstOrNull { it.id == groupId }?.name ?: strings.allConfigsFilter
    }

    Box(
        modifier = modifier.fillMaxSize(),
        contentAlignment = Alignment.TopCenter
    ) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .widthIn(max = 680.dp)
                .padding(horizontal = 16.dp)
        ) {
            Spacer(modifier = Modifier.height(14.dp))

            // Clean Minimal Header: v2Plus Brand + Ping Action + Add + Settings
            Row(
                modifier = Modifier.fillMaxWidth(),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Text(
                    text = strings.appName,
                    style = MaterialTheme.typography.headlineMedium,
                    fontWeight = FontWeight.Bold,
                    color = colorScheme.onBackground,
                    modifier = Modifier.testTag("app_brand_title")
                )

                Row(
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    if (uiState.allConfigs.isNotEmpty()) {
                        // Top-bar Magnifying Glass Search Toggle right beside Ping Test
                        FilledTonalIconButton(
                            onClick = {
                                if (isSearchOpen) {
                                    onSearchChange("")
                                    isSearchOpen = false
                                } else {
                                    isSearchOpen = true
                                }
                            },
                            colors = IconButtonDefaults.filledTonalIconButtonColors(
                                containerColor = if (isSearchOpen) colorScheme.primaryContainer else colorScheme.surfaceContainerHigh,
                                contentColor = if (isSearchOpen) colorScheme.onPrimaryContainer else colorScheme.onSurface
                            ),
                            modifier = Modifier
                                .size(42.dp)
                                .testTag("header_search_button")
                        ) {
                            Icon(
                                imageVector = if (isSearchOpen) Icons.Rounded.Close else Icons.Rounded.Search,
                                contentDescription = strings.searchPlaceholder,
                                modifier = Modifier.size(20.dp)
                            )
                        }

                        if (uiState.pingProgress.isRunning) {
                            FilledTonalButton(
                                onClick = onStopPingTests,
                                shape = RoundedCornerShape(14.dp),
                                contentPadding = PaddingValues(horizontal = 11.dp, vertical = 0.dp),
                                colors = ButtonDefaults.filledTonalButtonColors(
                                    containerColor = colorScheme.errorContainer,
                                    contentColor = colorScheme.error
                                ),
                                modifier = Modifier
                                    .height(42.dp)
                                    .testTag("stop_ping_button")
                            ) {
                                Icon(Icons.Rounded.Stop, contentDescription = null, modifier = Modifier.size(17.dp))
                                Spacer(modifier = Modifier.width(4.dp))
                                Text(
                                    text = "${uiState.pingProgress.completed}/${uiState.pingProgress.total}",
                                    fontFamily = JetBrainsMonoFontFamily,
                                    style = MaterialTheme.typography.labelLarge
                                )
                            }
                        } else {
                            FilledTonalButton(
                                onClick = onTestCurrentGroup,
                                shape = RoundedCornerShape(14.dp),
                                contentPadding = PaddingValues(horizontal = 12.dp, vertical = 0.dp),
                                colors = ButtonDefaults.filledTonalButtonColors(
                                    containerColor = colorScheme.primaryContainer,
                                    contentColor = colorScheme.onPrimaryContainer
                                ),
                                modifier = Modifier
                                    .height(42.dp)
                                    .testTag("test_all_pings_button")
                            ) {
                                Icon(Icons.Rounded.Speed, contentDescription = null, modifier = Modifier.size(17.dp))
                                Spacer(modifier = Modifier.width(5.dp))
                                Text(
                                    text = strings.testPingAction,
                                    style = MaterialTheme.typography.labelLarge
                                )
                            }
                        }
                    }

                    FilledTonalIconButton(
                        onClick = onOpenImport,
                        colors = IconButtonDefaults.filledTonalIconButtonColors(
                            containerColor = colorScheme.surfaceContainerHigh,
                            contentColor = colorScheme.onSurface
                        ),
                        modifier = Modifier
                            .size(42.dp)
                            .testTag("add_config_fab")
                    ) {
                        Icon(
                            imageVector = Icons.Rounded.Add,
                            contentDescription = strings.addConfigFab,
                            modifier = Modifier.size(21.dp)
                        )
                    }

                    FilledTonalIconButton(
                        onClick = onOpenSettings,
                        colors = IconButtonDefaults.filledTonalIconButtonColors(
                            containerColor = colorScheme.surfaceContainerHigh,
                            contentColor = colorScheme.onSurface
                        ),
                        modifier = Modifier
                            .size(42.dp)
                            .testTag("open_settings_button")
                    ) {
                        Icon(
                            imageVector = Icons.Outlined.Settings,
                            contentDescription = strings.tabSettings,
                            modifier = Modifier.size(20.dp)
                        )
                    }
                }
            }

            // Collapsible Search Input (only shown when user taps the header Search icon)
            AnimatedVisibility(visible = isSearchOpen && uiState.allConfigs.isNotEmpty()) {
                OutlinedTextField(
                    value = uiState.searchQuery,
                    onValueChange = onSearchChange,
                    placeholder = { Text(strings.searchPlaceholder, style = MaterialTheme.typography.bodyMedium) },
                    leadingIcon = {
                        Icon(
                            imageVector = Icons.Rounded.Search,
                            contentDescription = null,
                            tint = colorScheme.onSurfaceVariant,
                            modifier = Modifier.size(19.dp)
                        )
                    },
                    trailingIcon = {
                        IconButton(
                            onClick = {
                                onSearchChange("")
                                isSearchOpen = false
                            }
                        ) {
                            Icon(Icons.Rounded.Close, contentDescription = null, modifier = Modifier.size(18.dp))
                        }
                    },
                    singleLine = true,
                    shape = RoundedCornerShape(16.dp),
                    colors = OutlinedTextFieldDefaults.colors(
                        focusedContainerColor = colorScheme.surfaceContainer,
                        unfocusedContainerColor = colorScheme.surfaceContainer,
                        unfocusedBorderColor = Color.Transparent,
                        focusedBorderColor = colorScheme.primary.copy(alpha = 0.5f)
                    ),
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(top = 10.dp)
                        .focusRequester(searchFocusRequester)
                        .testTag("config_search_input")
                )
            }

            // Live importing status pill so users immediately know paste/subscription fetch is active
            AnimatedVisibility(visible = uiState.isImporting) {
                Surface(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(top = 10.dp)
                        .testTag("importing_status_banner"),
                    shape = RoundedCornerShape(14.dp),
                    color = colorScheme.primaryContainer.copy(alpha = 0.72f)
                ) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 14.dp, vertical = 10.dp),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(10.dp)
                    ) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(16.dp),
                            strokeWidth = 2.2.dp,
                            color = colorScheme.primary
                        )
                        Text(
                            text = strings.importingStatus,
                            style = MaterialTheme.typography.labelLarge,
                            fontWeight = FontWeight.SemiBold,
                            color = colorScheme.onPrimaryContainer
                        )
                    }
                }
            }

            val progress = uiState.pingProgress
            if (uiState.isRefreshingAllSubs) {
                LinearProgressIndicator(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(top = 10.dp)
                        .height(3.dp)
                        .clip(RoundedCornerShape(2.dp)),
                    color = colorScheme.primary,
                    trackColor = colorScheme.surfaceContainerHigh
                )
            } else if (progress.showProgress) {
                Column(Modifier.fillMaxWidth().padding(top = 8.dp)) {
                    LinearProgressIndicator(
                        progress = { progress.completed.toFloat() / progress.total },
                        modifier = Modifier.fillMaxWidth().height(3.dp).clip(RoundedCornerShape(2.dp)),
                        color = colorScheme.primary,
                        trackColor = colorScheme.surfaceContainerHigh
                    )
                    Text(
                        text = strings.pingSuccessLabel(progress.successful),
                        modifier = Modifier.padding(top = 3.dp).testTag("ping_success_count"),
                        style = MaterialTheme.typography.labelSmall,
                        color = colorScheme.onSurfaceVariant
                    )
                }
            }

            if (uiState.isInitialLoading) {
                // Prevent flashing "No Configs Yet" empty state while Room loads initial configs
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .weight(1f),
                    contentAlignment = Alignment.Center
                ) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(28.dp),
                        strokeWidth = 2.6.dp,
                        color = colorScheme.primary
                    )
                }
            } else if (uiState.allConfigs.isEmpty()) {
                // Clean Minimal Empty State
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .weight(1f),
                    contentAlignment = Alignment.Center
                ) {
                    Column(
                        horizontalAlignment = Alignment.CenterHorizontally,
                        modifier = Modifier.padding(horizontal = 24.dp)
                    ) {
                        Text(
                            text = strings.emptyConfigsTitle,
                            style = MaterialTheme.typography.titleLarge,
                            color = colorScheme.onSurface
                        )
                        Spacer(modifier = Modifier.height(18.dp))
                        Button(
                            onClick = onQuickPasteClipboard,
                            enabled = !uiState.isImporting,
                            shape = RoundedCornerShape(16.dp),
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(50.dp)
                                .testTag("configs_smart_paste_button")
                        ) {
                            if (uiState.isImporting) {
                                CircularProgressIndicator(
                                    modifier = Modifier.size(18.dp),
                                    strokeWidth = 2.2.dp,
                                    color = colorScheme.onPrimary
                                )
                                Spacer(modifier = Modifier.width(10.dp))
                                Text(strings.importingStatus)
                            } else {
                                Icon(Icons.Rounded.ContentPaste, contentDescription = null, modifier = Modifier.size(18.dp))
                                Spacer(modifier = Modifier.width(8.dp))
                                Text(strings.smartPasteClipboard)
                            }
                        }
                        Spacer(modifier = Modifier.height(10.dp))
                        FilledTonalButton(
                            onClick = onOpenQrScanner,
                            enabled = !uiState.isImporting,
                            shape = RoundedCornerShape(16.dp),
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(48.dp)
                                .testTag("configs_empty_qr_button")
                        ) {
                            Icon(Icons.Rounded.QrCodeScanner, contentDescription = null, modifier = Modifier.size(18.dp))
                            Spacer(modifier = Modifier.width(8.dp))
                            Text(strings.scanQrCode)
                        }
                        Spacer(modifier = Modifier.height(8.dp))
                        TextButton(
                            onClick = onLoadPreviewSamples,
                            enabled = !uiState.isImporting,
                            modifier = Modifier.testTag("configs_empty_preview_button")
                        ) {
                            Icon(Icons.Rounded.Science, contentDescription = null, modifier = Modifier.size(17.dp))
                            Spacer(modifier = Modifier.width(6.dp))
                            Text(strings.loadPreviewSamples)
                        }
                    }
                }
            } else {
                Spacer(modifier = Modifier.height(12.dp))

                // Unified Clean Row: Category/Subscriptions Selector + Auto-Connect Toggle + Sync Button
                val autoConnectOn = uiState.preferences.autoConnectEnabled
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Surface(
                        modifier = Modifier
                            .weight(1f)
                            .height(44.dp)
                            .clip(RoundedCornerShape(14.dp))
                            .clickable(onClick = onOpenSubscriptions)
                            .testTag("open_subscriptions_sheet_button"),
                        shape = RoundedCornerShape(14.dp),
                        color = colorScheme.surfaceContainer
                    ) {
                        Row(
                            modifier = Modifier
                                .fillMaxSize()
                                .padding(horizontal = 10.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.SpaceBetween
                        ) {
                            Row(
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.spacedBy(6.dp),
                                modifier = Modifier.weight(1f)
                            ) {
                                Icon(
                                    imageVector = Icons.Rounded.FolderCopy,
                                    contentDescription = null,
                                    tint = colorScheme.primary,
                                    modifier = Modifier.size(16.dp)
                                )
                                Text(
                                    text = activeCategoryTitle,
                                    style = MaterialTheme.typography.titleSmall,
                                    fontWeight = FontWeight.Medium,
                                    color = colorScheme.onSurface,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis,
                                    modifier = Modifier.weight(1f, fill = false)
                                )
                                Text(
                                    text = "(${uiState.filteredConfigs.size})",
                                    fontFamily = JetBrainsMonoFontFamily,
                                    fontSize = 11.5.sp,
                                    color = colorScheme.onSurfaceVariant,
                                    maxLines = 1
                                )
                            }

                            Icon(
                                imageVector = Icons.Rounded.KeyboardArrowDown,
                                contentDescription = strings.subscriptionsButton,
                                tint = colorScheme.onSurfaceVariant,
                                modifier = Modifier.size(18.dp)
                            )
                        }
                    }

                    // Auto-Connect Toggle Button right beside Category & Sync
                    Surface(
                        modifier = Modifier
                            .height(44.dp)
                            .clip(RoundedCornerShape(14.dp))
                            .clickable(onClick = onToggleAutoConnect)
                            .testTag("auto_connect_button"),
                        shape = RoundedCornerShape(14.dp),
                        color = if (autoConnectOn) {
                            extended.pingGood.copy(alpha = 0.16f)
                        } else {
                            colorScheme.surfaceContainerHigh
                        },
                        border = if (autoConnectOn) {
                            BorderStroke(1.2.dp, extended.pingGood.copy(alpha = 0.72f))
                        } else {
                            null
                        }
                    ) {
                        Row(
                            modifier = Modifier.padding(horizontal = 10.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(4.dp)
                        ) {
                            Icon(
                                imageVector = Icons.Rounded.Bolt,
                                contentDescription = strings.autoConnectAction,
                                tint = if (autoConnectOn) extended.pingGood else colorScheme.onSurfaceVariant,
                                modifier = Modifier.size(17.dp)
                            )
                            Text(
                                text = strings.autoConnectAction,
                                style = MaterialTheme.typography.labelLarge,
                                fontWeight = if (autoConnectOn) FontWeight.Bold else FontWeight.Medium,
                                color = if (autoConnectOn) extended.pingGood else colorScheme.onSurface,
                                maxLines = 1
                            )
                        }
                    }

                    // One-Tap Full Sync All Subscriptions & Configs Button
                    Surface(
                        modifier = Modifier
                            .height(44.dp)
                            .clip(RoundedCornerShape(14.dp))
                            .clickable(enabled = !uiState.isRefreshingAllSubs, onClick = onSyncAll)
                            .testTag("sync_all_button"),
                        shape = RoundedCornerShape(14.dp),
                        color = colorScheme.surfaceContainerHigh
                    ) {
                        Row(
                            modifier = Modifier.padding(horizontal = 10.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(5.dp)
                        ) {
                            if (uiState.isRefreshingAllSubs) {
                                CircularProgressIndicator(
                                    modifier = Modifier.size(15.dp),
                                    strokeWidth = 2.dp,
                                    color = colorScheme.primary
                                )
                            } else {
                                Icon(
                                    imageVector = Icons.Rounded.Sync,
                                    contentDescription = strings.syncAllAction,
                                    tint = colorScheme.primary,
                                    modifier = Modifier.size(17.dp)
                                )
                            }
                            Text(
                                text = strings.syncAllAction,
                                style = MaterialTheme.typography.labelLarge,
                                color = colorScheme.onSurface,
                                maxLines = 1
                            )
                        }
                    }
                }

                Spacer(modifier = Modifier.height(10.dp))

                val selectedSubscription = uiState.subscriptions.firstOrNull { it.id == uiState.selectedGroupId }
                if (selectedSubscription != null) {
                    Surface(
                        modifier = Modifier.fillMaxWidth().padding(bottom = 8.dp),
                        shape = RoundedCornerShape(12.dp),
                        color = colorScheme.surfaceContainerHigh
                    ) {
                        SubscriptionTrafficBar(selectedSubscription, Modifier.padding(horizontal = 12.dp, vertical = 8.dp))
                    }
                }
                val savedNotices = selectedSubscription?.panelNotices
                val notices = remember(savedNotices) {
                    subscriptionNoticesForDisplay(savedNotices?.lines().orEmpty())
                }
                if (notices.isNotEmpty()) {
                    Surface(
                        modifier = Modifier.fillMaxWidth().padding(bottom = 8.dp),
                        shape = RoundedCornerShape(12.dp),
                        color = colorScheme.surfaceContainerHigh
                    ) {
                        Column(Modifier.padding(10.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                            notices.forEach { notice ->
                                Text(
                                    text = notice,
                                    modifier = Modifier.fillMaxWidth(),
                                    style = MaterialTheme.typography.bodySmall,
                                    textAlign = TextAlign.Center
                                )
                            }
                        }
                    }
                }

                SubscriptionPurchaseBar()

                LazyColumn(
                    state = listState,
                    modifier = Modifier
                        .fillMaxWidth()
                        .weight(1f)
                        .testTag("configs_lazy_list"),
                    contentPadding = PaddingValues(top = 2.dp, bottom = 104.dp),
                    verticalArrangement = Arrangement.spacedBy(8.dp)
                ) {
                    items(
                        items = visibleConfigs,
                        key = { it.id },
                        contentType = { "config_card" }
                    ) { config ->
                        ConfigItemCard(
                            config = config,
                            isSelected = uiState.selectedConfig?.id == config.id,
                            isConnected = connectedConfigId == config.id,
                            isTesting = uiState.pingProgress.isTesting(config),
                            onSelect = {
                                pendingSelectionId = config.id
                                onSelectConfig(config.id)
                            },
                            onTestPing = { onTestSinglePing(config) },
                            onTogglePin = { onTogglePin(config) },
                            onShowQr = { onShowConfigQr(config) },
                            onCopyUri = { onCopyUri(config) },
                            onEdit = { onEditConfig(config) },
                            onDelete = { onDeleteConfig(config.id) }
                        )
                    }
                }
            }
        }

        // Floating Bottom Connection & Live Tap-to-Refresh Ping Dock Bar
        if (uiState.allConfigs.isNotEmpty()) {
            ConnectionBottomBar(
                activeConfig = activeBarConfig,
                connectionMode = uiState.preferences.connectionMode,
                connectionState = uiState.connectionState,
                isTestingPing = activeBarConfig?.let(uiState.pingProgress::isTesting) == true,
                onToggleConnect = onToggleConnect,
                onRefreshPing = onTestSinglePing,
                modifier = Modifier
                    .align(Alignment.BottomCenter)
                    .widthIn(max = 680.dp)
                    .padding(horizontal = 16.dp, vertical = 12.dp)
            )
        }
    }
}
