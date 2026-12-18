package com.example.data.local.entity

import androidx.room.Entity
import androidx.room.Index
import androidx.room.PrimaryKey

@Entity(
    tableName = "subscriptions",
    indices = [Index(value = ["url"], unique = true)]
)
data class SubscriptionEntity(
    @PrimaryKey(autoGenerate = true) val id: Long = 0L,
    val name: String,
    val url: String,
    val configCount: Int = 0,
    val lastUpdatedAt: Long = System.currentTimeMillis(),
    val uploadBytes: Long = 0,
    val downloadBytes: Long = 0,
    val totalBytes: Long = 0,
    val expireAt: Long = 0,
    val panelNotices: String? = null
)

/** A zero total in the provider header means it did not supply a finite limit. */
data class SubscriptionTraffic(
    val uploadBytes: Long,
    val downloadBytes: Long,
    val totalBytes: Long,
    val expireAt: Long
)
