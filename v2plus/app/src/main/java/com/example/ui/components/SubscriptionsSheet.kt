package com.example.ui.components

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.rounded.Add
import androidx.compose.material.icons.rounded.AllInclusive
import androidx.compose.material.icons.rounded.CheckCircle
import androidx.compose.material.icons.rounded.Dns
import androidx.compose.material.icons.rounded.QrCode2
import androidx.compose.material.icons.rounded.Refresh
import androidx.compose.material.icons.rounded.Sync
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.FilledTonalIconButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.IconButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.example.data.local.entity.SubscriptionEntity
import com.example.ui.i18n.LocalAppStrings
import com.example.ui.viewmodel.MainV2RayViewModel
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SubscriptionsSheet(
    subscriptions: List<SubscriptionEntity>,
    totalConfigsCount: Int,
    manualConfigsCount: Int,
    selectedGroupId: Long?,
    refreshingSubId: Long?,
    isRefreshingAll: Boolean,
    onSelectGroup: (Long?) -> Unit,
    onRefreshSubscription: (SubscriptionEntity) -> Unit,
    onRefreshAllSubscriptions: () -> Unit,
    onShowSubQr: (SubscriptionEntity) -> Unit,
    onDeleteSubscription: (Long) -> Unit,
    onOpenImport: () -> Unit,
    onDismiss: () -> Unit
) {
    val strings = LocalAppStrings.current
    val colorScheme = MaterialTheme.colorScheme
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)

    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = sheetState,
        containerColor = colorScheme.surface,
        shape = RoundedCornerShape(topStart = 28.dp, topEnd = 28.dp)
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .navigationBarsPadding()
                .verticalScroll(rememberScrollState())
                .padding(horizontal = 20.dp, vertical = 6.dp)
                .testTag("subscriptions_sheet"),
            verticalArrangement = Arrangement.spacedBy(10.dp)
        ) {
            // Header: Title + Update All + Add
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    text = strings.settingsSubscriptions,
                    style = MaterialTheme.typography.titleLarge,
                    fontWeight = FontWeight.Bold,
                    color = colorScheme.onSurface
                )

                Row(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    if (subscriptions.isNotEmpty()) {
                        FilledTonalButton(
                            onClick = onRefreshAllSubscriptions,
                            enabled = !isRefreshingAll,
                            shape = RoundedCornerShape(14.dp),
                            contentPadding = PaddingValues(horizontal = 12.dp, vertical = 0.dp),
                            modifier = Modifier
                                .height(40.dp)
                                .testTag("update_all_subs_button")
                        ) {
                            if (isRefreshingAll) {
                                CircularProgressIndicator(
                                    modifier = Modifier.size(15.dp),
                                    strokeWidth = 2.dp
                                )
                            } else {
                                Icon(
                                    imageVector = Icons.Rounded.Sync,
                                    contentDescription = null,
                                    modifier = Modifier.size(17.dp)
                                )
                            }
                            Spacer(modifier = Modifier.width(6.dp))
                            Text(strings.updateAllSubs, style = MaterialTheme.typography.labelLarge)
                        }
                    }

                    FilledTonalIconButton(
                        onClick = {
                            onDismiss()
                            onOpenImport()
                        },
                        colors = IconButtonDefaults.filledTonalIconButtonColors(
                            containerColor = colorScheme.surfaceContainerHigh,
                            contentColor = colorScheme.onSurface
                        ),
                        modifier = Modifier
                            .size(40.dp)
                            .testTag("subs_sheet_add_button")
                    ) {
                        Icon(
                            imageVector = Icons.Rounded.Add,
                            contentDescription = strings.addConfigFab,
                            modifier = Modifier.size(20.dp)
                        )
                    }
                }
            }

            // Quick Filter Row: All Configs & Direct Configs
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                QuickFilterCard(
                    title = strings.allConfigsFilter,
                    subtitle = strings.serversCount(totalConfigsCount),
                    icon = Icons.Rounded.AllInclusive,
                    selected = selectedGroupId == null,
                    onClick = {
                        onSelectGroup(null)
                        onDismiss()
                    },
                    modifier = Modifier
                        .weight(1f)
                        .testTag("subs_sheet_filter_all")
                )

                if (manualConfigsCount > 0) {
                    QuickFilterCard(
                        title = strings.directConfigsFilter,
                        subtitle = strings.serversCount(manualConfigsCount),
                        icon = Icons.Rounded.Dns,
                        selected = selectedGroupId == MainV2RayViewModel.GROUP_MANUAL_ID,
                        onClick = {
                            onSelectGroup(MainV2RayViewModel.GROUP_MANUAL_ID)
                            onDismiss()
                        },
                        modifier = Modifier
                            .weight(1f)
                            .testTag("subs_sheet_filter_manual")
                    )
                }
            }

            if (subscriptions.isEmpty()) {
                Surface(
                    shape = RoundedCornerShape(18.dp),
                    color = colorScheme.surfaceContainer,
                    modifier = Modifier.fillMaxWidth()
                ) {
                    Text(
                        text = strings.noSubscriptions,
                        style = MaterialTheme.typography.bodyMedium,
                        color = colorScheme.onSurfaceVariant,
                        modifier = Modifier.padding(18.dp)
                    )
                }
            } else {
                subscriptions.forEach { sub ->
                    val isSelected = selectedGroupId == sub.id
                    val isRefreshing = refreshingSubId == sub.id
                    SubscriptionRowCard(
                        subscription = sub,
                        isSelected = isSelected,
                        isRefreshing = isRefreshing,
                        onSelect = {
                            onSelectGroup(sub.id)
                            onDismiss()
                        },
                        onRefresh = { onRefreshSubscription(sub) },
                        onShowQr = { onShowSubQr(sub) },
                        onDelete = { onDeleteSubscription(sub.id) }
                    )
                }
            }

            Spacer(modifier = Modifier.height(14.dp))
        }
    }
}

@Composable
private fun QuickFilterCard(
    title: String,
    subtitle: String,
    icon: androidx.compose.ui.graphics.vector.ImageVector,
    selected: Boolean,
    onClick: () -> Unit,
    modifier: Modifier = Modifier
) {
    val colorScheme = MaterialTheme.colorScheme
    Surface(
        modifier = modifier
            .clip(RoundedCornerShape(16.dp))
            .clickable(onClick = onClick),
        shape = RoundedCornerShape(16.dp),
        color = if (selected) colorScheme.primaryContainer.copy(alpha = 0.45f) else colorScheme.surfaceContainer,
        border = if (selected) BorderStroke(1.2.dp, colorScheme.primary.copy(alpha = 0.6f)) else null
    ) {
        Row(
            modifier = Modifier.padding(horizontal = 12.dp, vertical = 12.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(10.dp)
        ) {
            Icon(
                imageVector = icon,
                contentDescription = null,
                tint = if (selected) colorScheme.primary else colorScheme.onSurfaceVariant,
                modifier = Modifier.size(20.dp)
            )
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = title,
                    style = MaterialTheme.typography.titleSmall,
                    fontWeight = FontWeight.SemiBold,
                    color = colorScheme.onSurface,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
                Text(
                    text = subtitle,
                    style = MaterialTheme.typography.labelSmall,
                    color = colorScheme.onSurfaceVariant,
                    maxLines = 1
                )
            }
        }
    }
}

@Composable
private fun SubscriptionRowCard(
    subscription: SubscriptionEntity,
    isSelected: Boolean,
    isRefreshing: Boolean,
    onSelect: () -> Unit,
    onRefresh: () -> Unit,
    onShowQr: () -> Unit,
    onDelete: () -> Unit
) {
    val strings = LocalAppStrings.current
    val colorScheme = MaterialTheme.colorScheme
    val updatedTime = SimpleDateFormat("HH:mm", Locale.US).format(Date(subscription.lastUpdatedAt))

    Surface(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(18.dp))
            .clickable(onClick = onSelect)
            .testTag("sub_sheet_item_${subscription.id}"),
        shape = RoundedCornerShape(18.dp),
        color = if (isSelected) colorScheme.primaryContainer.copy(alpha = 0.36f) else colorScheme.surfaceContainer,
        border = if (isSelected) BorderStroke(1.2.dp, colorScheme.primary.copy(alpha = 0.6f)) else null
    ) {
        Column(modifier = Modifier.padding(vertical = 8.dp)) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(start = 14.dp, end = 6.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                if (isSelected) {
                    Icon(
                        imageVector = Icons.Rounded.CheckCircle,
                        contentDescription = null,
                        tint = colorScheme.primary,
                        modifier = Modifier.size(18.dp)
                    )
                    Spacer(modifier = Modifier.width(10.dp))
                }

                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = subscription.name,
                        style = MaterialTheme.typography.titleSmall,
                        fontWeight = FontWeight.SemiBold,
                        color = colorScheme.onSurface,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                    Spacer(modifier = Modifier.height(2.dp))
                    Text(
                        text = "${strings.serversCount(subscription.configCount)} · $updatedTime",
                        style = MaterialTheme.typography.bodySmall,
                        color = colorScheme.onSurfaceVariant,
                        maxLines = 1
                    )
                }

                if (isRefreshing) {
                    CircularProgressIndicator(
                        modifier = Modifier
                            .padding(horizontal = 12.dp)
                            .size(18.dp),
                        strokeWidth = 2.dp
                    )
                } else {
                    IconButton(
                        onClick = onRefresh,
                        modifier = Modifier
                            .size(44.dp)
                            .testTag("sub_sheet_refresh_${subscription.id}")
                    ) {
                        Icon(
                            imageVector = Icons.Rounded.Refresh,
                            contentDescription = strings.refreshSub,
                            tint = colorScheme.primary,
                            modifier = Modifier.size(20.dp)
                        )
                    }
                }

                IconButton(
                    onClick = onShowQr,
                    modifier = Modifier
                        .size(44.dp)
                        .testTag("sub_sheet_qr_${subscription.id}")
                ) {
                    Icon(
                        imageVector = Icons.Rounded.QrCode2,
                        contentDescription = strings.actionShowQr,
                        tint = colorScheme.onSurfaceVariant,
                        modifier = Modifier.size(20.dp)
                    )
                }

                IconButton(
                    onClick = onDelete,
                    modifier = Modifier
                        .size(44.dp)
                        .testTag("sub_sheet_delete_${subscription.id}")
                ) {
                    Icon(
                        imageVector = Icons.Outlined.Delete,
                        contentDescription = strings.deleteSub,
                        tint = colorScheme.error.copy(alpha = 0.85f),
                        modifier = Modifier.size(19.dp)
                    )
                }
            }
            SubscriptionTrafficBar(
                subscription = subscription,
                modifier = Modifier.padding(horizontal = 14.dp)
            )
        }
    }
}
