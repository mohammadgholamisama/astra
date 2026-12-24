package com.example.di

import android.content.Context
import androidx.room.Room
import androidx.room.migration.Migration
import androidx.sqlite.db.SupportSQLiteDatabase
import com.example.data.local.NoraRayDatabase
import com.example.data.local.dao.V2RayDao
import com.example.service.AndroidTunCoreEngine
import com.example.service.TunnelCoreEngine
import dagger.Binds
import dagger.Module
import dagger.Provides
import dagger.hilt.InstallIn
import dagger.hilt.android.qualifiers.ApplicationContext
import dagger.hilt.components.SingletonComponent
import java.net.Inet4Address
import java.net.InetAddress
import java.util.concurrent.TimeUnit
import javax.inject.Singleton
import okhttp3.ConnectionPool
import okhttp3.Dns
import okhttp3.OkHttpClient

@Module
@InstallIn(SingletonComponent::class)
object AppModule {

    // Two shipped v6 layouts exist: one with quota fields and one with location fields.
    // Inspect the actual columns before adding anything. Never rebuild or erase the user's tables.
    internal fun migrateTo8(from: Int) = object : Migration(from, 8) {
        override fun migrate(db: SupportSQLiteDatabase) {
            fun addMissing(table: String, definitions: List<String>) {
                val columns = db.query("PRAGMA table_info($table)").use { cursor ->
                    val name = cursor.getColumnIndexOrThrow("name")
                    buildSet { while (cursor.moveToNext()) add(cursor.getString(name)) }
                }
                for (column in definitions) {
                    if (column.substringBefore(' ') !in columns) db.execSQL("ALTER TABLE $table ADD COLUMN $column")
                }
            }
            addMissing("v2ray_configs", listOf(
                "countryCode TEXT", "isTunnel INTEGER NOT NULL DEFAULT 0",
                "firstResponseMs INTEGER", "worstMs INTEGER", "transferMs INTEGER"
            ))
            addMissing("subscriptions", listOf("uploadBytes", "downloadBytes", "totalBytes", "expireAt")
                .map { "$it INTEGER NOT NULL DEFAULT 0" })
            db.execSQL("DROP INDEX IF EXISTS index_v2ray_configs_rawUri")
            db.execSQL("CREATE UNIQUE INDEX IF NOT EXISTS index_v2ray_configs_rawUri_subscriptionId ON v2ray_configs(rawUri, subscriptionId)")
        }
    }

    internal val resetTunnelHints = object : Migration(8, 9) {
        override fun migrate(db: SupportSQLiteDatabase) {
            db.execSQL("UPDATE v2ray_configs SET isTunnel = 0")
        }
    }

    internal val addPanelNotices = object : Migration(9, 10) {
        override fun migrate(db: SupportSQLiteDatabase) {
            db.execSQL("ALTER TABLE subscriptions ADD COLUMN panelNotices TEXT")
        }
    }

    @Provides
    @Singleton
    fun provideDatabase(@ApplicationContext context: Context): NoraRayDatabase {
        return Room.databaseBuilder(
            context,
            NoraRayDatabase::class.java,
            "noraray.db"
        )
            .addMigrations(migrateTo8(5), migrateTo8(6), migrateTo8(7), resetTunnelHints, addPanelNotices)
            .build()
    }

    @Provides
    @Singleton
    fun provideV2RayDao(database: NoraRayDatabase): V2RayDao {
        return database.v2RayDao()
    }

    @Provides
    @Singleton
    fun provideOkHttpClient(): OkHttpClient {
        // Prefer IPv4 first to avoid multi-second IPv6 stalls on mobile/Iranian ISPs & emulators
        val ipv4FirstDns = object : Dns {
            override fun lookup(hostname: String): List<InetAddress> {
                val all = Dns.SYSTEM.lookup(hostname)
                val v4 = all.filterIsInstance<Inet4Address>()
                if (v4.isEmpty() || v4.size == all.size) return all
                val others = all.filterNot { it is Inet4Address }
                return v4 + others
            }
        }

        return OkHttpClient.Builder()
            .dns(ipv4FirstDns)
            .connectionPool(ConnectionPool(8, 2, TimeUnit.MINUTES))
            .connectTimeout(7, TimeUnit.SECONDS)
            .readTimeout(10, TimeUnit.SECONDS)
            .writeTimeout(7, TimeUnit.SECONDS)
            .callTimeout(15, TimeUnit.SECONDS)
            .followRedirects(true)
            .followSslRedirects(false)
            .build()
    }
}

@Module
@InstallIn(SingletonComponent::class)
abstract class ServiceBindingsModule {

    @Binds
    @Singleton
    abstract fun bindTunnelCoreEngine(
        impl: AndroidTunCoreEngine
    ): TunnelCoreEngine
}
