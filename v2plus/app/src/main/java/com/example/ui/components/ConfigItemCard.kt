package com.example.ui.components

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.CheckCircle
import androidx.compose.material.icons.outlined.ContentCopy
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.Edit
import androidx.compose.material.icons.outlined.PushPin
import androidx.compose.material.icons.rounded.Bolt
import androidx.compose.material.icons.rounded.MoreVert
import androidx.compose.material.icons.rounded.Public
import androidx.compose.material.icons.rounded.PushPin
import androidx.compose.material.icons.rounded.QrCode2
import androidx.compose.material.icons.rounded.Speed
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.TextButton
import androidx.compose.material3.DropdownMenu
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.AbsoluteAlignment
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.TargetService
import com.example.domain.geo.ServerGeoResolver
import com.example.ui.i18n.LocalAppStrings
import com.example.ui.theme.JetBrainsMonoFontFamily
import com.example.ui.theme.LocalExtendedColors

@Composable
fun ConfigItemCard(
    config: V2RayConfigEntity,
    isSelected: Boolean,
    isConnected: Boolean,
    isTesting: Boolean,
    onSelect: () -> Unit,
    onTestPing: () -> Unit,
    onTogglePin: () -> Unit,
    onShowQr: () -> Unit,
    onCopyUri: () -> Unit,
    onEdit: () -> Unit,
    onDelete: () -> Unit,
    modifier: Modifier = Modifier
) {
    val strings = LocalAppStrings.current
    val colorScheme = MaterialTheme.colorScheme
    val extended = LocalExtendedColors.current
    var menuExpanded by remember { mutableStateOf(false) }

    var showQuality by remember(config.id) { mutableStateOf(false) }
    if (showQuality) {
        QualityDialog(config, onDismiss = { showQuality = false }, onTest = onTestPing)
    }
    val latencyMs = config.latencyMs
    val serviceScore = config.scoreForService(TargetService.GENERAL)

    val resolvedGeo = remember(config.countryCode, config.isTunnel, config.remark, config.host, config.sni) {
        val inferred = ServerGeoResolver.inferInitialGeo(config.remark, config.host, config.sni)
        val storedCode = config.countryCode?.takeIf { it != ServerGeoResolver.IRAN_CODE }
        val finalCode = storedCode ?: inferred.countryCode
        val finalTunnel = config.isTunnel
        finalCode to finalTunnel
    }

    val isTunnel = resolvedGeo.second
    val isReachableTunnel = isTunnel && latencyMs != null && latencyMs > 0
    val containerColor = if (isSelected) colorScheme.primaryContainer else colorScheme.surfaceContainer
    val borderStroke = when {
        isSelected -> BorderStroke(2.dp, colorScheme.primary)
        isConnected -> BorderStroke(1.dp, extended.pingGood)
        else -> null
    }

    val metaLine = remember(config.protocol, config.network, config.security) {
        buildString {
            append(config.protocolEnum.displayName)
            if (config.network.isNotBlank()) {
                append(" · ")
                append(config.network.uppercase())
            }
            if (config.security.isNotBlank() && config.security != "none") {
                append(" · ")
                append(config.security.uppercase())
            }
        }
    }

    Surface(
        modifier = modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(18.dp))
            .clickable(onClick = onSelect)
            .testTag("config_card_${config.id}"),
        shape = RoundedCornerShape(18.dp),
        color = containerColor,
        border = borderStroke
    ) {
        Row(
            modifier = Modifier
                .fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Row(
                modifier = Modifier
                    .weight(1f)
                    .padding(start = if (isTunnel) 9.dp else 12.dp, end = 6.dp, top = 10.dp, bottom = 10.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
            // Right-side (RTL start) Country Flag Badge + Iran Sub-Flag for Tunnel servers
            CountryFlagBadge(
                countryCode = resolvedGeo.first,
                isTunnel = isTunnel,
                isReachableTunnel = isReachableTunnel,
                isConnected = isConnected,
                isSelected = isSelected
            )

            Spacer(modifier = Modifier.width(10.dp))

            // Clean 2-Line Hierarchy
            Column(modifier = Modifier.weight(1f)) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(5.dp)
                ) {
                    if (isSelected) {
                        Icon(Icons.Rounded.CheckCircle, contentDescription = "Selected",
                            tint = colorScheme.primary, modifier = Modifier.size(19.dp))
                    }
                    if (config.isPinned) {
                        Icon(
                            imageVector = Icons.Rounded.PushPin,
                            contentDescription = strings.actionPin,
                            tint = colorScheme.primary,
                            modifier = Modifier.size(14.dp)
                        )
                    }
                    Text(
                        text = config.remark,
                        fontSize = 13.sp,
                        lineHeight = 17.sp,
                        fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Medium,
                        color = if (isSelected) colorScheme.onPrimaryContainer else colorScheme.onSurface,
                        maxLines = if (isTunnel) Int.MAX_VALUE else 2,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.weight(1f, fill = false)
                    )
                }

                Spacer(modifier = Modifier.height(4.dp))

                Text(
                    text = metaLine,
                    fontFamily = JetBrainsMonoFontFamily,
                    fontSize = 11.sp,
                    color = colorScheme.onSurfaceVariant,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
                if (!isTesting) {
                    if (latencyMs != null && latencyMs <= 0) {
                        Text(
                            text = strings.serviceFailedLabel,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.SemiBold,
                            color = extended.pingSlow,
                            maxLines = 1
                        )
                    } else if (serviceScore > 0) {
                        val dropPct = config.packetLossPct ?: 0
                        val jitter = config.jitterMs
                        val qualityLabel = when {
                            jitter != null -> {
                                val tone = when {
                                    serviceScore >= 80 && dropPct == 0 -> extended.pingGood
                                    serviceScore >= 60 -> extended.pingMedium
                                    else -> extended.pingMuted
                                }
                                tone to strings.jitterShort(jitter)
                            }
                            dropPct > 0 || config.transferMs == -1 -> null
                            serviceScore >= 82 -> extended.pingGood to strings.stabilityNoDrop
                            serviceScore >= 62 -> extended.pingMedium to strings.stabilityGood
                            else -> extended.pingSlow to strings.stabilityFair
                        }
                        qualityLabel?.let { (tone, label) ->
                            Text(
                                text = label,
                                fontSize = 11.sp,
                                fontWeight = FontWeight.Medium,
                                color = tone,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                    }
                }
            }

            Spacer(modifier = Modifier.width(8.dp))

            PingBadge(
                latencyMs = latencyMs,
                isTesting = isTesting,
                modifier = Modifier
                    .clip(RoundedCornerShape(12.dp))
                    .clickable(onClick = onTestPing)
                    .testTag("config_ping_badge_${config.id}")
            )

            Box {
                IconButton(
                    onClick = { menuExpanded = true },
                    modifier = Modifier
                        .size(44.dp)
                        .testTag("config_menu_${config.id}")
                ) {
                    Icon(
                        imageVector = Icons.Rounded.MoreVert,
                        contentDescription = strings.actionEdit,
                        tint = colorScheme.onSurfaceVariant.copy(alpha = 0.72f),
                        modifier = Modifier.size(18.dp)
                    )
                }

                if (menuExpanded) {
                    DropdownMenu(
                        expanded = true,
                        onDismissRequest = { menuExpanded = false }
                    ) {
                        DropdownMenuItem(
                            text = { Text(if (config.isPinned) strings.actionUnpin else strings.actionPin) },
                            leadingIcon = {
                                Icon(
                                    imageVector = if (config.isPinned) Icons.Rounded.PushPin else Icons.Outlined.PushPin,
                                    contentDescription = null,
                                    tint = if (config.isPinned) colorScheme.primary else colorScheme.onSurface,
                                    modifier = Modifier.size(18.dp)
                                )
                            },
                            onClick = {
                                menuExpanded = false
                                onTogglePin()
                            }
                        )
                        DropdownMenuItem(
                            text = { Text(strings.actionTestPing) },
                            leadingIcon = {
                                Icon(Icons.Rounded.Speed, contentDescription = null, modifier = Modifier.size(18.dp))
                            },
                            onClick = {
                                menuExpanded = false
                                onTestPing()
                            }
                        )
                        if (latencyMs != null) {
                            DropdownMenuItem(
                                text = { Text(strings.qualityDetails) },
                                leadingIcon = { Icon(Icons.Rounded.Speed, contentDescription = null) },
                                onClick = {
                                    menuExpanded = false
                                    showQuality = true
                                }
                            )
                        }
                        DropdownMenuItem(
                            text = { Text(strings.actionShowQr) },
                            leadingIcon = {
                                Icon(Icons.Rounded.QrCode2, contentDescription = null, modifier = Modifier.size(18.dp))
                            },
                            onClick = {
                                menuExpanded = false
                                onShowQr()
                            }
                        )
                        DropdownMenuItem(
                            text = { Text(strings.actionCopyUri) },
                            leadingIcon = {
                                Icon(Icons.Outlined.ContentCopy, contentDescription = null, modifier = Modifier.size(18.dp))
                            },
                            onClick = {
                                menuExpanded = false
                                onCopyUri()
                            }
                        )
                        DropdownMenuItem(
                            text = { Text(strings.actionEdit) },
                            leadingIcon = {
                                Icon(Icons.Outlined.Edit, contentDescription = null, modifier = Modifier.size(18.dp))
                            },
                            onClick = {
                                menuExpanded = false
                                onEdit()
                            }
                        )
                        DropdownMenuItem(
                            text = { Text(strings.actionDelete, color = colorScheme.error) },
                            leadingIcon = {
                                Icon(
                                    Icons.Outlined.Delete,
                                    contentDescription = null,
                                    tint = colorScheme.error,
                                    modifier = Modifier.size(18.dp)
                                )
                            },
                            onClick = {
                                menuExpanded = false
                                onDelete()
                            }
                        )
                    }
                }
            }
            }
        }
    }
}

@Composable
private fun CountryFlagBadge(
    countryCode: String?,
    isTunnel: Boolean,
    isReachableTunnel: Boolean,
    isConnected: Boolean,
    isSelected: Boolean
) {
    val colorScheme = MaterialTheme.colorScheme
    val extended = LocalExtendedColors.current
    val tunnelAccent = colorScheme.primary
    val safeCode = countryCode?.takeIf { it != ServerGeoResolver.IRAN_CODE }
    val mainFlag = remember(safeCode) { ServerGeoResolver.countryCodeToFlagEmoji(safeCode) }

    val badgeBg = when {
        isTunnel && isConnected -> tunnelAccent.copy(alpha = 0.16f)
        isReachableTunnel -> tunnelAccent.copy(alpha = 0.18f)
        isTunnel -> tunnelAccent.copy(alpha = 0.10f)
        else -> colorScheme.surfaceContainerHighest.copy(alpha = 0.65f)
    }

    val badgeBorder = when {
        isTunnel && isConnected -> extended.pingGood.copy(alpha = 0.72f)
        isReachableTunnel -> tunnelAccent.copy(alpha = 0.80f)
        isTunnel -> tunnelAccent.copy(alpha = 0.45f)
        else -> colorScheme.outlineVariant.copy(alpha = 0.25f)
    }

    val tunnelLabel = LocalAppStrings.current.tunnelFastBadge
    val badgeModifier = if (isTunnel) {
        Modifier.semantics { contentDescription = tunnelLabel }
    } else Modifier
    Box(modifier = badgeModifier.size(44.dp)) {
        // Center box with the main destination country flag
        Box(
            modifier = Modifier
                .size(44.dp)
                .clip(RoundedCornerShape(13.dp))
                .background(badgeBg)
                .border(1.dp, badgeBorder, RoundedCornerShape(13.dp)),
            contentAlignment = Alignment.Center
        ) {
            if (mainFlag != null) {
                Text(
                    text = mainFlag,
                    fontSize = 22.sp,
                    lineHeight = 24.sp
                )
            } else {
                Icon(
                    imageVector = Icons.Rounded.Public,
                    contentDescription = null,
                    tint = colorScheme.onSurfaceVariant.copy(alpha = 0.75f),
                    modifier = Modifier.size(21.dp)
                )
            }
        }

        // Bottom-left tiny Iran flag badge when server is an Iran tunnel
        if (isTunnel) {
            Box(
                modifier = Modifier
                    .align(AbsoluteAlignment.BottomLeft)
                    .padding(1.dp)
                    .clip(RoundedCornerShape(6.dp))
                    .background(colorScheme.surface.copy(alpha = 0.92f))
                    .border(0.7.dp, colorScheme.outlineVariant.copy(alpha = 0.45f), RoundedCornerShape(6.dp))
                    .padding(horizontal = 3.dp, vertical = 0.5.dp),
                contentAlignment = Alignment.Center
            ) {
                Text(
                    text = ServerGeoResolver.IRAN_FLAG,
                    fontSize = 10.sp,
                    lineHeight = 11.sp
                )
            }
        }

        // Top-right active/selected status dot
        if (isConnected || isSelected) {
            Box(
                modifier = Modifier
                    .align(AbsoluteAlignment.TopRight)
                    .size(8.dp)
                    .clip(CircleShape)
                    .background(when {
                        !isTunnel -> colorScheme.onSurfaceVariant
                        isConnected -> extended.pingGood
                        else -> tunnelAccent
                    })
                    .border(1.2.dp, colorScheme.surface, CircleShape)
            )
        }
    }
}

@Composable
fun ProtocolChip(text: String) {
    Box(
        modifier = Modifier
            .clip(RoundedCornerShape(6.dp))
            .background(MaterialTheme.colorScheme.secondaryContainer.copy(alpha = 0.7f))
            .padding(horizontal = 6.dp, vertical = 2.dp)
    ) {
        Text(
            text = text,
            fontFamily = JetBrainsMonoFontFamily,
            fontWeight = FontWeight.SemiBold,
            fontSize = 10.sp,
            color = MaterialTheme.colorScheme.onSecondaryContainer
        )
    }
}

@Composable
private fun QualityDialog(config: V2RayConfigEntity, onDismiss: () -> Unit, onTest: () -> Unit) {
    val strings = LocalAppStrings.current
    fun time(value: Int?) = value?.takeIf { it > 0 }?.let { "$it ms" } ?: "—"
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(strings.qualityDetails) },
        text = {
            Column(
                modifier = Modifier.verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(12.dp)
            ) {
                Text(config.remark, maxLines = 2, overflow = TextOverflow.Ellipsis,
                    color = MaterialTheme.colorScheme.primary, fontWeight = FontWeight.Bold)
                val values = listOf(
                    strings.firstResponse to time(config.firstResponseMs),
                    strings.medianResponse to time(config.latencyMs),
                    strings.worstResponse to time(config.worstMs),
                    strings.jitterLabel to (config.jitterMs?.let { "$it ms" } ?: "—"),
                    strings.failedRequests to (config.packetLossPct?.let { "$it%" } ?: "—"),
                    strings.transferLabel to time(config.transferMs)
                )
                for ((name, value) in values) {
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Text(name, Modifier.weight(1f), style = MaterialTheme.typography.bodyMedium)
                        Text(value, Modifier.weight(0.85f, fill = false), fontWeight = FontWeight.SemiBold, style = MaterialTheme.typography.bodyMedium)
                    }
                }
            }
        },
        confirmButton = {
            TextButton(onClick = { onDismiss(); onTest() }) { Text(strings.actionTestPing) }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text(strings.closeAction) } }
    )
}
