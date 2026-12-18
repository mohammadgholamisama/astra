package com.example.ui.components

import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.animateDpAsState
import androidx.compose.animation.core.tween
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
import androidx.compose.material.icons.rounded.PowerSettingsNew
import androidx.compose.material.icons.rounded.Public
import androidx.compose.material.icons.rounded.Refresh
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.AbsoluteAlignment
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.ConnectionMode
import com.example.domain.geo.ServerGeoResolver
import com.example.service.VpnConnectionState
import com.example.ui.i18n.LocalAppStrings
import com.example.ui.theme.JetBrainsMonoFontFamily
import java.util.Locale
import kotlinx.coroutines.delay

@Composable
fun ConnectionBottomBar(
    activeConfig: V2RayConfigEntity?,
    connectionMode: ConnectionMode,
    connectionState: VpnConnectionState,
    isTestingPing: Boolean,
    onToggleConnect: () -> Unit,
    onRefreshPing: (V2RayConfigEntity) -> Unit,
    modifier: Modifier = Modifier
) {
    val strings = LocalAppStrings.current

    val isConnected = connectionState is VpnConnectionState.Connected
    val isConnecting = connectionState is VpnConnectionState.Connecting
    val connectedAtMillis = (connectionState as? VpnConnectionState.Connected)?.connectedAtMillis

    // Dedicated high-contrast flagship dock palette — intentionally distinct from both dark & light page backgrounds
    val emeraldAccent = Color(0xFF34D399)
    val tealAccent = Color(0xFF2EE6C5)
    val skyAccent = Color(0xFF60A5FA)
    val redOffAccent = Color(0xFFEF4444)
    val redOffDeep = Color(0xFFB91C1C)
    val redOffSoft = Color(0xFFFB7185)
    val dockTextPrimary = Color(0xFFF4F7FD)
    val dockTextSecondary = Color(0xFF9FB0CC)

    val dockBaseColor by animateColorAsState(
        targetValue = when {
            isConnected -> Color(0xFF0E292A)
            isConnecting -> Color(0xFF14243D)
            else -> Color(0xFF18243A)
        },
        animationSpec = tween(320),
        label = "dock_base_bg"
    )

    val dockBorderColor by animateColorAsState(
        targetValue = when {
            isConnected -> emeraldAccent.copy(alpha = 0.68f)
            isConnecting -> skyAccent.copy(alpha = 0.62f)
            else -> Color(0xFF34486A).copy(alpha = 0.85f)
        },
        animationSpec = tween(300),
        label = "dock_border"
    )

    val dockBorderWidth by animateDpAsState(
        targetValue = if (isConnected) 1.5.dp else 1.1.dp,
        animationSpec = tween(260),
        label = "dock_border_width"
    )

    val statusColor by animateColorAsState(
        targetValue = when {
            isConnected -> emeraldAccent
            isConnecting -> skyAccent
            else -> redOffSoft
        },
        animationSpec = tween(260),
        label = "dock_status_color"
    )

    val statusPillBg by animateColorAsState(
        targetValue = when {
            isConnected -> emeraldAccent.copy(alpha = 0.18f)
            isConnecting -> skyAccent.copy(alpha = 0.18f)
            else -> redOffAccent.copy(alpha = 0.18f)
        },
        animationSpec = tween(260),
        label = "dock_pill_bg"
    )

    val testedLatencyMs = activeConfig?.latencyMs

    val resolvedGeo = remember(
        activeConfig?.countryCode,
        activeConfig?.isTunnel,
        activeConfig?.remark,
        activeConfig?.host,
        activeConfig?.sni
    ) {
        if (activeConfig == null) {
            null to false
        } else {
            val inferred = ServerGeoResolver.inferInitialGeo(
                activeConfig.remark,
                activeConfig.host,
                activeConfig.sni
            )
            val storedCode = activeConfig.countryCode?.takeIf { it != ServerGeoResolver.IRAN_CODE }
            val finalCode = storedCode ?: inferred.countryCode
            val finalTunnel = activeConfig.isTunnel
            finalCode to finalTunnel
        }
    }

    val barGradient = when {
        isConnected -> Brush.horizontalGradient(
            colors = listOf(
                emeraldAccent.copy(alpha = 0.22f),
                tealAccent.copy(alpha = 0.10f),
                Color(0xFF0E292A).copy(alpha = 0.35f)
            )
        )

        isConnecting -> Brush.horizontalGradient(
            colors = listOf(
                skyAccent.copy(alpha = 0.18f),
                tealAccent.copy(alpha = 0.08f),
                Color.Transparent
            )
        )

        else -> Brush.verticalGradient(
            colors = listOf(
                Color(0xFF223352).copy(alpha = 0.55f),
                Color(0xFF141F33).copy(alpha = 0.90f)
            )
        )
    }

    Surface(
        modifier = modifier
            .fillMaxWidth()
            .testTag("connection_bottom_bar"),
        shape = RoundedCornerShape(28.dp),
        color = dockBaseColor,
        border = BorderStroke(dockBorderWidth, dockBorderColor),
        tonalElevation = 8.dp,
        shadowElevation = 14.dp
    ) {
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .background(barGradient)
        ) {
            // Subtle luminous top accent highlight bar
            Box(
                modifier = Modifier
                    .align(Alignment.TopCenter)
                    .fillMaxWidth(0.56f)
                    .height(2.dp)
                    .clip(RoundedCornerShape(bottomStart = 4.dp, bottomEnd = 4.dp))
                    .background(
                        Brush.horizontalGradient(
                            colors = listOf(
                                Color.Transparent,
                                when {
                                    isConnected -> emeraldAccent.copy(alpha = 0.85f)
                                    isConnecting -> skyAccent.copy(alpha = 0.75f)
                                    else -> Color.White.copy(alpha = 0.18f)
                                },
                                Color.Transparent
                            )
                        )
                    )
            )

            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 14.dp, vertical = 12.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(12.dp)
            ) {
                // Interactive Server Info + Tap-to-Refresh Ping Area
                Row(
                    modifier = Modifier
                        .weight(1f)
                        .clip(RoundedCornerShape(18.dp))
                        .clickable(enabled = activeConfig != null) {
                            activeConfig?.let { onRefreshPing(it) }
                        }
                        .padding(horizontal = 4.dp, vertical = 4.dp)
                        .testTag("bottom_bar_ping_area"),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(10.dp)
                ) {
                    // Compact Flag Badge for active server
                    DockFlagMiniBadge(
                        countryCode = resolvedGeo.first,
                        isTunnel = resolvedGeo.second,
                        accentColor = statusColor,
                        isActive = isConnected || isConnecting
                    )

                    Column(
                        modifier = Modifier.weight(1f),
                        verticalArrangement = Arrangement.spacedBy(6.dp)
                    ) {
                        // Row 1: Server Remark + Live Session Timer
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(6.dp)
                        ) {
                            Text(
                                text = activeConfig?.remark ?: strings.noServerSelected,
                                style = MaterialTheme.typography.titleSmall,
                                fontWeight = FontWeight.Bold,
                                color = dockTextPrimary,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis,
                                modifier = Modifier.weight(1f, fill = false)
                            )

                            if (connectedAtMillis != null) {
                                SessionTimer(connectedAtMillis, emeraldAccent)
                            }
                        }

                        // Row 2: Status Pill + Mode Chip + Live Ping Pill
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(6.dp)
                        ) {
                            Row(
                                modifier = Modifier
                                    .clip(RoundedCornerShape(9.dp))
                                    .background(statusPillBg)
                                    .padding(horizontal = 8.dp, vertical = 3.dp),
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.spacedBy(5.dp)
                            ) {
                                Box(
                                    modifier = Modifier.size(9.dp),
                                    contentAlignment = Alignment.Center
                                ) {
                                    Box(
                                        modifier = Modifier
                                            .size(6.dp)
                                            .clip(CircleShape)
                                            .background(statusColor)
                                    )
                                }
                                Text(
                                    text = when {
                                        isConnected -> strings.statusOn
                                        isConnecting -> strings.statusConnecting
                                        else -> strings.statusOff
                                    },
                                    fontSize = 10.5.sp,
                                    fontWeight = FontWeight.Bold,
                                    color = statusColor,
                                    maxLines = 1
                                )
                            }

                            Box(
                                modifier = Modifier
                                    .clip(RoundedCornerShape(8.dp))
                                    .background(Color.White.copy(alpha = 0.08f))
                                    .padding(horizontal = 6.dp, vertical = 3.dp)
                            ) {
                                Text(
                                    text = if (connectionMode == ConnectionMode.PROXY_ONLY) "PROXY" else "TUN",
                                    fontFamily = JetBrainsMonoFontFamily,
                                    fontSize = 9.5.sp,
                                    fontWeight = FontWeight.SemiBold,
                                    color = dockTextSecondary,
                                    maxLines = 1
                                )
                            }

                            if (activeConfig != null) {
                                ActivePingPill(
                                    latencyMs = testedLatencyMs,
                                    isTesting = isTestingPing
                                )
                            }
                        }
                    }
                }

                // Hero Power Switch Button — Glowing Emerald ON vs Unmistakable Crimson Red OFF
                Box(
                    contentAlignment = Alignment.Center,
                    modifier = Modifier.size(64.dp)
                ) {
                    if (isConnected || isConnecting) {
                        Box(Modifier.size(62.dp).clip(CircleShape).background(statusColor.copy(alpha = 0.26f)))
                    }

                    val buttonBgBrush = when {
                        isConnected -> Brush.linearGradient(
                            colors = listOf(emeraldAccent, tealAccent)
                        )

                        isConnecting -> Brush.linearGradient(
                            colors = listOf(skyAccent, tealAccent)
                        )

                        else -> Brush.linearGradient(
                            colors = listOf(redOffAccent, redOffDeep)
                        )
                    }

                    val buttonBorder = when {
                        isConnected -> BorderStroke(1.8.dp, Color.White.copy(alpha = 0.45f))
                        isConnecting -> BorderStroke(1.6.dp, skyAccent.copy(alpha = 0.7f))
                        else -> BorderStroke(1.6.dp, redOffSoft.copy(alpha = 0.75f))
                    }

                    Box(
                        modifier = Modifier
                            .size(56.dp)
                            .clip(CircleShape)
                            .background(buttonBgBrush)
                            .border(buttonBorder, CircleShape)
                            .clickable(onClick = onToggleConnect)
                            .testTag("bottom_bar_connect_button"),
                        contentAlignment = Alignment.Center
                    ) {
                        if (isConnecting) {
                            CircularProgressIndicator(
                                modifier = Modifier.size(25.dp),
                                strokeWidth = 2.6.dp,
                                color = Color.White
                            )
                        } else {
                            Icon(
                                imageVector = Icons.Rounded.PowerSettingsNew,
                                contentDescription = if (isConnected) strings.disconnectAction else strings.connectAction,
                                tint = if (isConnected) Color(0xFF042621) else Color.White,
                                modifier = Modifier.size(27.dp)
                            )
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun DockFlagMiniBadge(
    countryCode: String?,
    isTunnel: Boolean,
    accentColor: Color,
    isActive: Boolean
) {
    val safeCode = countryCode?.takeIf { it != ServerGeoResolver.IRAN_CODE }
    val flag = remember(safeCode) { ServerGeoResolver.countryCodeToFlagEmoji(safeCode) }

    Box(modifier = Modifier.size(40.dp)) {
        Box(
            modifier = Modifier
                .size(40.dp)
                .clip(RoundedCornerShape(13.dp))
                .background(Color.White.copy(alpha = if (isActive) 0.12f else 0.08f))
                .border(
                    width = 1.dp,
                    color = if (isActive) accentColor.copy(alpha = 0.55f) else Color.White.copy(alpha = 0.14f),
                    shape = RoundedCornerShape(13.dp)
                ),
            contentAlignment = Alignment.Center
        ) {
            if (flag != null) {
                Text(
                    text = flag,
                    fontSize = 20.sp,
                    lineHeight = 22.sp
                )
            } else {
                Icon(
                    imageVector = Icons.Rounded.Public,
                    contentDescription = null,
                    tint = Color(0xFF9FB0CC),
                    modifier = Modifier.size(19.dp)
                )
            }
        }

        if (isTunnel) {
            Box(
                modifier = Modifier
                    .align(AbsoluteAlignment.BottomLeft)
                    .padding(1.dp)
                    .clip(RoundedCornerShape(5.dp))
                    .background(Color(0xFF101929))
                    .border(0.6.dp, Color.White.copy(alpha = 0.25f), RoundedCornerShape(5.dp))
                    .padding(horizontal = 2.5.dp, vertical = 0.5.dp),
                contentAlignment = Alignment.Center
            ) {
                Text(
                    text = ServerGeoResolver.IRAN_FLAG,
                    fontSize = 9.sp,
                    lineHeight = 10.sp
                )
            }
        }
    }
}

// Keep the clock in its own restart scope. No per-frame work while the tunnel is idle.
@Composable
private fun SessionTimer(start: Long, color: Color) {
    var elapsed by remember(start) { mutableLongStateOf(0L) }
    LaunchedEffect(start) {
        while (true) {
            elapsed = ((System.currentTimeMillis() - start) / 1000L).coerceAtLeast(0L)
            delay(1000L)
        }
    }
    Text(
        text = formatDuration(elapsed),
        fontFamily = JetBrainsMonoFontFamily,
        fontSize = 11.sp,
        fontWeight = FontWeight.SemiBold,
        color = color,
        maxLines = 1
    )
}

@Composable
private fun ActivePingPill(
    latencyMs: Int?,
    isTesting: Boolean
) {
    val strings = LocalAppStrings.current
    val pingGood = Color(0xFF34D399)
    val pingMedium = Color(0xFFFBBF24)
    val pingSlow = Color(0xFFFB7185)
    val skyAccent = Color(0xFF60A5FA)
    val tealAccent = Color(0xFF2EE6C5)

    val accentColor: Color
    val label: String
    val isMono: Boolean
    val bars: Int

    when {
        isTesting -> {
            accentColor = skyAccent
            label = strings.pingTesting
            isMono = false
            bars = 0
        }

        latencyMs == null -> {
            accentColor = tealAccent
            label = strings.tapToRefreshPing
            isMono = false
            bars = 0
        }

        latencyMs <= 0 -> {
            accentColor = pingSlow
            label = strings.pingTimeout
            isMono = false
            bars = 0
        }

        latencyMs <= GOOD_PING_MAX_MS -> {
            accentColor = pingGood
            label = "$latencyMs ms"
            isMono = true
            bars = 3
        }

        latencyMs <= MEDIUM_PING_MAX_MS -> {
            accentColor = pingMedium
            label = "$latencyMs ms"
            isMono = true
            bars = 2
        }

        else -> {
            accentColor = pingSlow
            label = "$latencyMs ms"
            isMono = true
            bars = 1
        }
    }

    Row(
        modifier = Modifier
            .clip(RoundedCornerShape(9.dp))
            .background(accentColor.copy(alpha = 0.16f))
            .border(0.8.dp, accentColor.copy(alpha = 0.30f), RoundedCornerShape(9.dp))
            .padding(horizontal = 8.dp, vertical = 3.dp)
            .testTag("bottom_bar_ping_pill"),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(4.dp)
    ) {
        if (isTesting) {
            CircularProgressIndicator(
                modifier = Modifier.size(10.dp),
                strokeWidth = 1.6.dp,
                color = accentColor
            )
        } else if (bars > 0) {
            MiniBars(level = bars, color = accentColor)
        }

        Text(
            text = label,
            color = accentColor,
            fontFamily = if (isMono) JetBrainsMonoFontFamily else MaterialTheme.typography.labelSmall.fontFamily,
            fontSize = 11.sp,
            fontWeight = FontWeight.SemiBold,
            maxLines = 1
        )

        if (!isTesting) {
            Icon(
                imageVector = Icons.Rounded.Refresh,
                contentDescription = strings.tapToRefreshPing,
                tint = accentColor.copy(alpha = 0.85f),
                modifier = Modifier.size(11.dp)
            )
        }
    }
}

@Composable
private fun MiniBars(level: Int, color: Color) {
    Row(
        verticalAlignment = Alignment.Bottom,
        horizontalArrangement = Arrangement.spacedBy(1.5.dp)
    ) {
        val heights = listOf(4.dp, 6.5.dp, 9.5.dp)
        heights.forEachIndexed { idx, h ->
            Box(
                modifier = Modifier
                    .width(2.2.dp)
                    .height(h)
                    .clip(RoundedCornerShape(1.dp))
                    .background(if (idx < level) color else color.copy(alpha = 0.25f))
            )
        }
    }
}

private fun formatDuration(totalSeconds: Long): String {
    val hours = totalSeconds / 3600
    val minutes = (totalSeconds % 3600) / 60
    val seconds = totalSeconds % 60
    return if (hours > 0) {
        String.format(Locale.US, "%02d:%02d:%02d", hours, minutes, seconds)
    } else {
        String.format(Locale.US, "%02d:%02d", minutes, seconds)
    }
}
