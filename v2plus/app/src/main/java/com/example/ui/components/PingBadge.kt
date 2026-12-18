package com.example.ui.components

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.ui.i18n.LocalAppStrings
import com.example.ui.theme.JetBrainsMonoFontFamily
import com.example.ui.theme.LocalExtendedColors

internal const val GOOD_PING_MAX_MS = 200
internal const val MEDIUM_PING_MAX_MS = 400

@Composable
fun PingBadge(
    latencyMs: Int?,
    isTesting: Boolean,
    modifier: Modifier = Modifier
) {
    val strings = LocalAppStrings.current
    val extended = LocalExtendedColors.current

    val accentColor: Color
    val labelText: String
    val isMono: Boolean
    val signalBars: Int

    when {
        isTesting -> {
            accentColor = MaterialTheme.colorScheme.secondary
            labelText = strings.pingTesting
            isMono = false
            signalBars = 0
        }

        latencyMs == null -> {
            accentColor = extended.pingMuted
            labelText = strings.pingUntested
            isMono = false
            signalBars = 0
        }

        latencyMs <= 0 -> {
            accentColor = extended.pingSlow
            labelText = strings.pingTimeout
            isMono = false
            signalBars = 0
        }

        latencyMs <= GOOD_PING_MAX_MS -> {
            accentColor = extended.pingGood
            labelText = "${latencyMs} ms"
            isMono = true
            signalBars = 3
        }

        latencyMs <= MEDIUM_PING_MAX_MS -> {
            accentColor = extended.pingMedium
            labelText = "${latencyMs} ms"
            isMono = true
            signalBars = 2
        }

        else -> {
            accentColor = extended.pingSlow
            labelText = "${latencyMs} ms"
            isMono = true
            signalBars = 1
        }
    }

    Row(
        modifier = modifier
            .clip(RoundedCornerShape(12.dp))
            .background(accentColor.copy(alpha = 0.13f))
            .border(1.dp, accentColor.copy(alpha = 0.25f), RoundedCornerShape(12.dp))
            .padding(horizontal = 10.dp, vertical = 5.dp)
            .testTag("ping_badge"),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(6.dp)
    ) {
        if (isTesting) {
            CircularProgressIndicator(
                modifier = Modifier.size(11.dp),
                strokeWidth = 1.8.dp,
                color = accentColor
            )
        } else if (signalBars > 0) {
            SignalBarsMini(level = signalBars, color = accentColor)
        } else {
            Box(
                modifier = Modifier
                    .size(6.dp)
                    .clip(RoundedCornerShape(3.dp))
                    .background(accentColor)
            )
        }

        Text(
            text = labelText,
            color = accentColor,
            fontFamily = if (isMono) JetBrainsMonoFontFamily else MaterialTheme.typography.labelMedium.fontFamily,
            fontWeight = FontWeight.SemiBold,
            fontSize = 11.5.sp,
            maxLines = 1
        )
    }
}

@Composable
private fun SignalBarsMini(level: Int, color: Color) {
    Row(
        verticalAlignment = Alignment.Bottom,
        horizontalArrangement = Arrangement.spacedBy(1.5.dp)
    ) {
        val heights = listOf(4.dp, 7.dp, 10.dp)
        heights.forEachIndexed { idx, barHeight ->
            Box(
                modifier = Modifier
                    .width(2.5.dp)
                    .height(barHeight)
                    .clip(RoundedCornerShape(1.dp))
                    .background(if (idx < level) color else color.copy(alpha = 0.24f))
            )
        }
    }
}
