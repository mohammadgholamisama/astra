package com.example.ui.components

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import com.example.data.local.entity.SubscriptionEntity
import com.example.ui.i18n.LocalAppStrings
import java.text.NumberFormat

@Composable
internal fun SubscriptionTrafficBar(subscription: SubscriptionEntity, modifier: Modifier = Modifier) {
    val strings = LocalAppStrings.current
    val colors = MaterialTheme.colorScheme
    val upload = subscription.uploadBytes.coerceAtLeast(0)
    val download = subscription.downloadBytes.coerceAtLeast(0)
    val used = upload + download.coerceAtMost(Long.MAX_VALUE - upload)
    val total = subscription.totalBytes.takeIf { it > 0 }
    val remaining = total?.let { (it - used).coerceAtLeast(0) }

    Column(
        modifier = modifier.fillMaxWidth().testTag("subscription_traffic_${subscription.id}"),
        verticalArrangement = Arrangement.spacedBy(4.dp)
    ) {
        if (subscription.totalBytes == 0L && used == 0L) {
            Text(strings.trafficUnavailable, style = MaterialTheme.typography.labelSmall,
                color = colors.onSurfaceVariant)
        } else {
            if (total != null) {
                val ratio = (used.toDouble() / total).toFloat().coerceIn(0f, 1f)
                LinearProgressIndicator(
                    progress = { ratio },
                    modifier = Modifier.fillMaxWidth().height(3.dp),
                    color = if (remaining == 0L) colors.error else colors.primary,
                    trackColor = colors.surfaceVariant
                )
            }
            val values = remember(used, remaining, total) {
                listOf(used, remaining, total).map { it?.let(::formatTrafficBytes) ?: "—" }
            }
            val labels = listOf(strings.trafficUsed, strings.trafficRemaining, strings.trafficTotal)
            val alignments = listOf(TextAlign.Start, TextAlign.Center, TextAlign.End)
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                labels.forEachIndexed { index, label ->
                    Text(
                        text = buildAnnotatedString {
                            append(label)
                            append(' ')
                            withStyle(SpanStyle(
                                color = if (index == 0) colors.primary else colors.onSurface,
                                fontWeight = FontWeight.SemiBold
                            )) {
                                append("\u2066${values[index]}\u2069")
                            }
                        },
                        modifier = Modifier.weight(1f),
                        style = MaterialTheme.typography.labelSmall,
                        color = colors.onSurfaceVariant,
                        textAlign = alignments[index]
                    )
                }
            }
        }
    }
}

private fun formatTrafficBytes(bytes: Long): String {
    val units = listOf("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB")
    var value = bytes.toDouble()
    var unit = 0
    while (value >= 1024 && unit < units.lastIndex) {
        value /= 1024
        unit++
    }
    val formatted = NumberFormat.getNumberInstance().apply { maximumFractionDigits = 2 }.format(value)
    return "$formatted ${units[unit]}"
}
