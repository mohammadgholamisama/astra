package com.example.data.local

import androidx.room.Database
import androidx.room.RoomDatabase
import com.example.data.local.dao.V2RayDao
import com.example.data.local.entity.SubscriptionEntity
import com.example.data.local.entity.V2RayConfigEntity

@Database(
    entities = [V2RayConfigEntity::class, SubscriptionEntity::class],
    version = 10,
    exportSchema = false
)
abstract class NoraRayDatabase : RoomDatabase() {
    abstract fun v2RayDao(): V2RayDao
}
