package com.example.ui.components

import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.widget.Toast
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.rounded.OpenInNew
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.unit.dp

private const val BOT_NAME = "ConfigPlus_Bot"
private const val START_PARAMETER = "camp_button_app_v2plus"
private val telegramLink = Uri.parse("tg://resolve?domain=$BOT_NAME&start=$START_PARAMETER")
private val webLink = Uri.parse("https://t.me/$BOT_NAME?start=$START_PARAMETER")

@Composable
fun SubscriptionPurchaseBar(modifier: Modifier = Modifier) {
    val context = LocalContext.current
    Surface(
        onClick = { openSubscriptionBot(context) },
        modifier = modifier
            .fillMaxWidth()
            .padding(vertical = 1.dp)
            .testTag("subscription_purchase_link"),
        shape = RoundedCornerShape(8.dp),
        color = MaterialTheme.colorScheme.surfaceContainerHigh,
        contentColor = MaterialTheme.colorScheme.primary
    ) {
        Row(
            modifier = Modifier.heightIn(min = 34.dp).padding(horizontal = 8.dp, vertical = 1.dp),
            horizontalArrangement = Arrangement.spacedBy(5.dp, Alignment.CenterHorizontally),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text("خرید و تمدید اشتراک", style = MaterialTheme.typography.labelMedium)
            Icon(Icons.AutoMirrored.Rounded.OpenInNew, contentDescription = null, modifier = Modifier.size(13.dp))
        }
    }
}

private fun openSubscriptionBot(context: Context) {
    val nativeIntent = Intent(Intent.ACTION_VIEW, telegramLink)
    val destinations = listOf(
        Intent(nativeIntent).setPackage("org.telegram.messenger"),
        nativeIntent,
        Intent(Intent.ACTION_VIEW, webLink)
    )
    for (intent in destinations) {
        try {
            context.startActivity(intent)
            return
        } catch (_: ActivityNotFoundException) {
            // Try the next handler if this Telegram client or browser is absent.
        }
    }
    Toast.makeText(context, "باز کردن لینک ممکن نبود", Toast.LENGTH_SHORT).show()
}
