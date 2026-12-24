package com.example.ui.screens

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.rounded.ArrowBack
import androidx.compose.material.icons.automirrored.rounded.KeyboardArrowRight
import androidx.compose.material.icons.outlined.CleaningServices
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.Info
import androidx.compose.material.icons.rounded.Apps
import androidx.compose.material.icons.rounded.BatteryChargingFull
import androidx.compose.material.icons.rounded.Refresh
import androidx.compose.material.icons.rounded.SimCard
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.SegmentedButton
import androidx.compose.material3.SegmentedButtonDefaults
import androidx.compose.material3.SingleChoiceSegmentedButtonRow
import androidx.compose.material3.Slider
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.example.data.local.entity.SubscriptionEntity
import com.example.data.model.AppLanguage
import com.example.data.model.AppThemeMode
import com.example.data.model.ConnectionMode
import com.example.ui.components.ExcludedAppsSheet
import com.example.ui.i18n.LocalAppStrings
import com.example.ui.theme.JetBrainsMonoFontFamily
import com.example.ui.theme.LocalExtendedColors
import com.example.ui.viewmodel.SettingsUiState
import kotlin.math.roundToInt

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
fun SettingsScreen(
    reporting: Boolean,
    onReporting: (Boolean) -> Unit,
    onPrivacy: () -> Unit,
    uiState: SettingsUiState,
    isBatteryUnrestricted: Boolean,
    onSelectLanguage: (AppLanguage) -> Unit,
    onSelectTheme: (AppThemeMode) -> Unit,
    onSelectConnectionMode: (ConnectionMode) -> Unit,
    onToggleExcludedApp: (String) -> Unit,
    onClearExcludedApps: () -> Unit,
    onOpenApnSimSettings: () -> Unit,
    onRequestBatteryUnrestricted: () -> Unit,
    onToggleAutoPing: (Boolean) -> Unit,
    onToggleAutoSort: (Boolean) -> Unit,
    onChangePingTimeout: (Int) -> Unit,
    onRefreshSubscription: (SubscriptionEntity) -> Unit,
    onDeleteSubscription: (Long) -> Unit,
    onCleanUnreachable: () -> Unit,
    onNavigateBack: () -> Unit,
    modifier: Modifier = Modifier
) {
    val strings = LocalAppStrings.current
    val colorScheme = MaterialTheme.colorScheme
    val extended = LocalExtendedColors.current
    val prefs = uiState.preferences
    var showExcludedAppsSheet by remember { mutableStateOf(false) }

    Box(
        modifier = modifier.fillMaxSize(),
        contentAlignment = Alignment.TopCenter
    ) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .widthIn(max = 700.dp)
                .verticalScroll(rememberScrollState())
                .padding(horizontal = 16.dp, vertical = 14.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp)
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                IconButton(
                    onClick = onNavigateBack,
                    modifier = Modifier
                        .size(48.dp)
                        .testTag("settings_back_button")
                ) {
                    Icon(
                        imageVector = Icons.AutoMirrored.Rounded.ArrowBack,
                        contentDescription = strings.navigateBack,
                        tint = colorScheme.onBackground
                    )
                }
                Text(
                    text = strings.tabSettings,
                    style = MaterialTheme.typography.headlineMedium,
                    color = colorScheme.onBackground
                )
            }

            // Connection Mode (TUN + Proxy / Proxy Only) & Excluded Apps (Split Tunneling)
            SettingsSectionCard(title = strings.settingsConnection) {
                Text(
                    text = strings.connectionModeTitle,
                    style = MaterialTheme.typography.titleSmall,
                    color = colorScheme.onSurface
                )
                Spacer(modifier = Modifier.height(8.dp))
                val modes = listOf(
                    ConnectionMode.TUN_AND_PROXY to strings.modeTunAndProxy,
                    ConnectionMode.PROXY_ONLY to strings.modeProxyOnly
                )
                SingleChoiceSegmentedButtonRow(modifier = Modifier.fillMaxWidth()) {
                    modes.forEachIndexed { index, (mode, label) ->
                        SegmentedButton(
                            selected = prefs.connectionMode == mode,
                            onClick = { onSelectConnectionMode(mode) },
                            shape = SegmentedButtonDefaults.itemShape(index, modes.size),
                            modifier = Modifier.testTag("conn_mode_${mode.name}")
                        ) {
                            Text(label, maxLines = 1)
                        }
                    }
                }
                Spacer(modifier = Modifier.height(8.dp))
                Text(
                    text = if (prefs.connectionMode == ConnectionMode.TUN_AND_PROXY) {
                        strings.modeTunAndProxyHint
                    } else {
                        strings.modeProxyOnlyHint
                    },
                    style = MaterialTheme.typography.bodySmall,
                    color = colorScheme.onSurfaceVariant
                )

                HorizontalDivider(
                    modifier = Modifier.padding(vertical = 12.dp),
                    color = extended.cardBorder
                )

                // Excluded Apps (Per-App VPN Bypass)
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(14.dp))
                        .clickable { showExcludedAppsSheet = true }
                        .padding(vertical = 8.dp)
                        .testTag("excluded_apps_button"),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Icon(
                        imageVector = Icons.Rounded.Apps,
                        contentDescription = null,
                        tint = colorScheme.primary,
                        modifier = Modifier.size(22.dp)
                    )
                    Spacer(modifier = Modifier.width(12.dp))
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = strings.excludedAppsTitle,
                            style = MaterialTheme.typography.titleSmall,
                            color = colorScheme.onSurface
                        )
                        Text(
                            text = if (prefs.connectionMode == ConnectionMode.PROXY_ONLY) {
                                strings.excludedAppsDisabledInProxy
                            } else if (prefs.excludedAppPackages.isEmpty()) {
                                strings.excludedAppsNone
                            } else {
                                strings.excludedAppsCount(prefs.excludedAppPackages.size)
                            },
                            style = MaterialTheme.typography.bodySmall,
                            color = colorScheme.onSurfaceVariant
                        )
                    }
                    Icon(
                        imageVector = Icons.AutoMirrored.Rounded.KeyboardArrowRight,
                        contentDescription = null,
                        tint = colorScheme.onSurfaceVariant,
                        modifier = Modifier.size(20.dp)
                    )
                }
            }

            val privacy = com.example.privacyText(prefs.language)
            SettingsSectionCard(title = privacy.policyTitle) {
                Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                    Text(privacy.qualityTitle, Modifier.weight(1f), style = MaterialTheme.typography.titleSmall)
                    androidx.compose.material3.Switch(checked = reporting, onCheckedChange = onReporting)
                }
                Text(privacy.quality, style = MaterialTheme.typography.bodySmall)
                androidx.compose.material3.TextButton(onClick = onPrivacy) { Text(privacy.policyTitle) }
            }

            // Network & System Shortcuts (APN / SIM Settings + Unrestricted Battery)
            SettingsSectionCard(title = strings.settingsNetworkSystem) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(14.dp))
                        .clickable(onClick = onOpenApnSimSettings)
                        .padding(vertical = 8.dp)
                        .testTag("open_apn_sim_settings_button"),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Icon(
                        imageVector = Icons.Rounded.SimCard,
                        contentDescription = null,
                        tint = colorScheme.primary,
                        modifier = Modifier.size(22.dp)
                    )
                    Spacer(modifier = Modifier.width(12.dp))
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = strings.apnSimSettingsTitle,
                            style = MaterialTheme.typography.titleSmall,
                            color = colorScheme.onSurface
                        )
                        Text(
                            text = strings.apnSimSettingsSubtitle,
                            style = MaterialTheme.typography.bodySmall,
                            color = colorScheme.onSurfaceVariant
                        )
                    }
                    Icon(
                        imageVector = Icons.AutoMirrored.Rounded.KeyboardArrowRight,
                        contentDescription = null,
                        tint = colorScheme.onSurfaceVariant,
                        modifier = Modifier.size(20.dp)
                    )
                }

                HorizontalDivider(
                    modifier = Modifier.padding(vertical = 10.dp),
                    color = extended.cardBorder
                )

                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(14.dp))
                        .clickable(enabled = !isBatteryUnrestricted, onClick = onRequestBatteryUnrestricted)
                        .padding(vertical = 8.dp)
                        .testTag("battery_unrestricted_button"),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Icon(
                        imageVector = Icons.Rounded.BatteryChargingFull,
                        contentDescription = null,
                        tint = if (isBatteryUnrestricted) extended.pingGood else colorScheme.secondary,
                        modifier = Modifier.size(22.dp)
                    )
                    Spacer(modifier = Modifier.width(12.dp))
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = strings.batteryUnrestrictedTitle,
                            style = MaterialTheme.typography.titleSmall,
                            color = colorScheme.onSurface
                        )
                        Text(
                            text = if (isBatteryUnrestricted) {
                                strings.batteryUnrestrictedGranted
                            } else {
                                strings.batteryUnrestrictedPending
                            },
                            style = MaterialTheme.typography.bodySmall,
                            color = if (isBatteryUnrestricted) extended.pingGood else colorScheme.onSurfaceVariant
                        )
                    }
                }
            }

            // Appearance & Language Card
            SettingsSectionCard(title = strings.settingsAppearance) {
                Text(
                    text = strings.settingsLanguage,
                    style = MaterialTheme.typography.titleSmall,
                    color = colorScheme.onSurface
                )
                Spacer(modifier = Modifier.height(8.dp))
                val languages = listOf(
                    Triple(AppLanguage.FA, "🇮🇷", strings.langPersian),
                    Triple(AppLanguage.EN, "🇬🇧", strings.langEnglish),
                    Triple(AppLanguage.AR_IQ, "🇮🇶", strings.langIraqi),
                    Triple(AppLanguage.RU, "🇷🇺", strings.langRussian),
                    Triple(AppLanguage.ZH, "🇨🇳", strings.langChinese)
                )
                FlowRow(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp)
                ) {
                    languages.forEach { (lang, flag, label) ->
                        FilterChip(
                            selected = prefs.language == lang,
                            onClick = { onSelectLanguage(lang) },
                            label = { Text("$flag  $label", maxLines = 1) },
                            modifier = Modifier.testTag("lang_${lang.name}")
                        )
                    }
                }

                Spacer(modifier = Modifier.height(16.dp))

                Text(
                    text = strings.settingsTheme,
                    style = MaterialTheme.typography.titleSmall,
                    color = colorScheme.onSurface
                )
                Spacer(modifier = Modifier.height(8.dp))
                val themes = listOf(
                    AppThemeMode.SYSTEM to strings.themeSystem,
                    AppThemeMode.DARK to strings.themeDark,
                    AppThemeMode.LIGHT to strings.themeLight
                )
                SingleChoiceSegmentedButtonRow(modifier = Modifier.fillMaxWidth()) {
                    themes.forEachIndexed { index, (mode, label) ->
                        SegmentedButton(
                            selected = prefs.themeMode == mode,
                            onClick = { onSelectTheme(mode) },
                            shape = SegmentedButtonDefaults.itemShape(index, themes.size),
                            modifier = Modifier.testTag("theme_${mode.name}")
                        ) {
                            Text(label, maxLines = 1)
                        }
                    }
                }
            }

            // Ping Engine Settings
            SettingsSectionCard(title = strings.settingsPingEngine) {
                SettingsSwitchRow(
                    title = strings.autoPingTitle,
                    subtitle = strings.autoPingSubtitle,
                    checked = prefs.autoPingOnImport,
                    onCheckedChange = onToggleAutoPing,
                    tag = "switch_auto_ping"
                )

                HorizontalDivider(
                    modifier = Modifier.padding(vertical = 12.dp),
                    color = extended.cardBorder
                )

                SettingsSwitchRow(
                    title = strings.autoSortTitle,
                    subtitle = strings.autoSortSubtitle,
                    checked = prefs.autoSortByPing,
                    onCheckedChange = onToggleAutoSort,
                    tag = "switch_auto_sort"
                )

                HorizontalDivider(
                    modifier = Modifier.padding(vertical = 12.dp),
                    color = extended.cardBorder
                )

                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text(
                        text = strings.pingTimeoutLabel,
                        style = MaterialTheme.typography.titleSmall,
                        color = colorScheme.onSurface
                    )
                    Text(
                        text = "${prefs.pingTimeoutMs} ms",
                        fontFamily = JetBrainsMonoFontFamily,
                        style = MaterialTheme.typography.labelLarge,
                        color = colorScheme.primary
                    )
                }
                Slider(
                    value = prefs.pingTimeoutMs.coerceIn(3000, 10000).toFloat(),
                    onValueChange = { raw ->
                        val snapped = ((raw / 500f).roundToInt() * 500).coerceIn(3000, 10000)
                        onChangePingTimeout(snapped)
                    },
                    valueRange = 3000f..10000f,
                    steps = 13,
                    modifier = Modifier.testTag("ping_timeout_slider")
                )
            }

            // Subscriptions Manager
            SettingsSectionCard(title = strings.settingsSubscriptions) {
                if (uiState.subscriptions.isEmpty()) {
                    Text(
                        text = strings.noSubscriptions,
                        style = MaterialTheme.typography.bodyMedium,
                        color = colorScheme.onSurfaceVariant
                    )
                } else {
                    uiState.subscriptions.forEachIndexed { idx, sub ->
                        if (idx > 0) {
                            HorizontalDivider(
                                modifier = Modifier.padding(vertical = 8.dp),
                                color = extended.cardBorder
                            )
                        }
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text(
                                    text = sub.name,
                                    style = MaterialTheme.typography.titleMedium,
                                    color = colorScheme.onSurface,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis
                                )
                                Text(
                                    text = "${strings.serversCount(sub.configCount)} • ${sub.url}",
                                    style = MaterialTheme.typography.bodySmall,
                                    color = colorScheme.onSurfaceVariant,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis
                                )
                            }
                            if (uiState.refreshingSubId == sub.id) {
                                CircularProgressIndicator(
                                    modifier = Modifier
                                        .padding(12.dp)
                                        .size(20.dp),
                                    strokeWidth = 2.dp
                                )
                            } else {
                                IconButton(
                                    onClick = { onRefreshSubscription(sub) },
                                    modifier = Modifier
                                        .size(48.dp)
                                        .testTag("refresh_sub_${sub.id}")
                                ) {
                                    Icon(
                                        imageVector = Icons.Rounded.Refresh,
                                        contentDescription = strings.refreshSub,
                                        tint = colorScheme.primary
                                    )
                                }
                            }
                            IconButton(
                                onClick = { onDeleteSubscription(sub.id) },
                                modifier = Modifier
                                    .size(48.dp)
                                    .testTag("delete_sub_${sub.id}")
                            ) {
                                Icon(
                                    imageVector = Icons.Outlined.Delete,
                                    contentDescription = strings.deleteSub,
                                    tint = colorScheme.error
                                )
                            }
                        }
                    }
                }
            }

            // Maintenance Card
            SettingsSectionCard(title = strings.settingsMaintenance) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(14.dp))
                        .clickable(onClick = onCleanUnreachable)
                        .padding(vertical = 8.dp)
                        .testTag("clean_unreachable_button"),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Icon(
                        imageVector = Icons.Outlined.CleaningServices,
                        contentDescription = null,
                        tint = colorScheme.error,
                        modifier = Modifier.size(22.dp)
                    )
                    Spacer(modifier = Modifier.width(12.dp))
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = strings.cleanUnreachable,
                            style = MaterialTheme.typography.titleSmall,
                            color = colorScheme.onSurface
                        )
                        Text(
                            text = strings.cleanUnreachableSub,
                            style = MaterialTheme.typography.bodySmall,
                            color = colorScheme.onSurfaceVariant
                        )
                    }
                }
            }

            // Core Architecture & Privacy Info
            Surface(
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(22.dp),
                color = colorScheme.surfaceContainer,
                border = BorderStroke(1.dp, extended.cardBorder)
            ) {
                Row(
                    modifier = Modifier.padding(16.dp),
                    verticalAlignment = Alignment.Top
                ) {
                    Icon(
                        imageVector = Icons.Outlined.Info,
                        contentDescription = null,
                        tint = colorScheme.secondary,
                        modifier = Modifier.size(22.dp)
                    )
                    Spacer(modifier = Modifier.width(12.dp))
                    Column {
                        Text(
                            text = strings.aboutCoreTitle,
                            style = MaterialTheme.typography.titleSmall,
                            color = colorScheme.onSurface
                        )
                        Spacer(modifier = Modifier.height(6.dp))
                        Text(
                            text = strings.aboutCoreBody,
                            style = MaterialTheme.typography.bodySmall,
                            color = colorScheme.onSurfaceVariant
                        )
                    }
                }
            }

            Spacer(modifier = Modifier.height(16.dp))
        }
    }

    if (showExcludedAppsSheet) {
        ExcludedAppsSheet(
            excludedPackages = prefs.excludedAppPackages,
            onTogglePackage = onToggleExcludedApp,
            onClearAll = onClearExcludedApps,
            onDismiss = { showExcludedAppsSheet = false }
        )
    }
}

@Composable
private fun SettingsSectionCard(
    title: String,
    content: @Composable () -> Unit
) {
    val colorScheme = MaterialTheme.colorScheme
    val extended = LocalExtendedColors.current

    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Text(
            text = title,
            style = MaterialTheme.typography.labelLarge,
            color = colorScheme.primary,
            modifier = Modifier.padding(horizontal = 4.dp)
        )
        Surface(
            modifier = Modifier.fillMaxWidth(),
            shape = RoundedCornerShape(22.dp),
            color = colorScheme.surfaceContainer,
            border = BorderStroke(1.dp, extended.cardBorder)
        ) {
            Column(modifier = Modifier.padding(16.dp)) {
                content()
            }
        }
    }
}

@Composable
private fun SettingsSwitchRow(
    title: String,
    subtitle: String,
    checked: Boolean,
    onCheckedChange: (Boolean) -> Unit,
    tag: String
) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween
    ) {
        Column(modifier = Modifier.weight(1f)) {
            Text(
                text = title,
                style = MaterialTheme.typography.titleSmall,
                color = MaterialTheme.colorScheme.onSurface
            )
            Spacer(modifier = Modifier.height(2.dp))
            Text(
                text = subtitle,
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
        }
        Spacer(modifier = Modifier.width(12.dp))
        Switch(
            checked = checked,
            onCheckedChange = onCheckedChange,
            modifier = Modifier.testTag(tag)
        )
    }
}
