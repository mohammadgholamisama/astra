package com.example

import android.content.Context
import androidx.room.Room
import androidx.test.core.app.ApplicationProvider
import com.example.data.local.NoraRayDatabase
import com.example.data.local.dao.MetricBatchEntry
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.TargetService
import com.example.di.AppModule
import kotlinx.coroutines.runBlocking
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class QualityStorageTest {
    @Test fun physicalMobileOperatorPrefersTheNetworkCode() {
        assertEquals("mci", com.example.data.repository.mobileOperator("43211", "Rightel"))
        assertEquals("rightel", com.example.data.repository.mobileOperator("43220", "MCI"))
        assertEquals("irancell", com.example.data.repository.mobileOperator("", "MTN-Irancell"))
        assertEquals("auto", com.example.data.repository.mobileOperator("", ""))
    }

    @Test fun base64SubscriptionCountsServersNotBannersOrRepeats() {
        val parser = com.example.domain.parser.V2RayUriParser()
        val rows = (1..101).map {
            "vless://00000000-0000-0000-0000-000000000000@server$it.example.com:443?security=tls#example"
        }
        val payload = (rows + rows.first() + "vless://info@notice.invalid:80#info").joinToString("\r\n")
        val encoded = android.util.Base64.encodeToString(payload.toByteArray(), android.util.Base64.DEFAULT)
        val parsed = parser.parseBulkText(encoded)
        assertEquals(101, parsed.parsed.size)
        assertEquals(1, parsed.duplicateCount)
        assertEquals(1, parsed.invalidCount)
    }

    @Test fun astraQualityReportsPingAndJitterWithoutUploadingTheConfig() = runBlocking {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val report = kotlinx.coroutines.CompletableDeferred<org.json.JSONObject>()
        val client = okhttp3.OkHttpClient.Builder().addInterceptor { chain ->
            val request = chain.request()
            val buffer = okio.Buffer()
            checkNotNull(request.body).writeTo(buffer)
            report.complete(org.json.JSONObject(buffer.readUtf8()))
            okhttp3.Response.Builder().request(request).protocol(okhttp3.Protocol.HTTP_1_1)
                .code(204).message("OK")
                .body("".toResponseBody()).build()
        }.build()
        context.getSharedPreferences("astra_subscription_quality", Context.MODE_PRIVATE)
            .edit().remove("quality_network_opt_in").apply()
        val reporter = com.example.data.repository.SubscriptionQualityReporter(context, client)
        reporter.setConsent(true)
        val expiry = System.currentTimeMillis() / 1000 + 300
        val grant = checkNotNull(com.example.data.repository.QualityGrant.parse(
            "https://panel.example/ping-api/api/v1/sub-quality",
            "${"1".repeat(32)}.$expiry.${"2".repeat(64)}"
        ))
        val link = "vless://00000000-0000-0000-0000-000000000000@node.example:443?host=edge.example#private"
        val proof = "ZW5kcG9pbnQ.${"a".repeat(32)}"
        val signed = "$link~astra-q2.$proof"
        val body = android.util.Base64.encodeToString(signed.toByteArray(), android.util.Base64.NO_WRAP)
        val feed = com.example.data.repository.readQualityFeed(body)
        val config = com.example.domain.parser.V2RayUriParser().parseBulkText(feed.body, subscriptionId = 987L)
            .parsed.single()
        reporter.setGrant(987L, grant, feed.proofs)
        try {
            val other = config.copy(id = 1234L, rawUri = link.replace("node.example", "foreign.example"))
            val run = checkNotNull(reporter.beginRun(listOf(config, other)))
            run.record(other.id, com.example.domain.ping.RealDelayMeasurement(1, 0, 0, 100))
            run.record(config.id, com.example.domain.ping.RealDelayMeasurement(115, 13, 5, 98, transferMs = 180))
            run.finish()
            val payload = kotlinx.coroutines.withTimeout(8_000) { report.await() }
            assertEquals(1, payload.getInt("selected"))
            val samples = payload.getJSONArray("samples")
            assertEquals(1, samples.length())
            val metrics = samples.getJSONObject(0)
            assertEquals(proof, metrics.getString("proof"))
            assertEquals(5, metrics.getInt("loss_pct"))
            assertEquals(115, metrics.getInt("ping_ms"))
            assertEquals(13, metrics.getInt("jitter_ms"))
            assertFalse(payload.toString().contains("00000000-0000-0000-0000-000000000000"))
            assertFalse(payload.toString().contains("private"))
        } finally {
            reporter.setGrant(987L, null)
        }
    }

    @Test fun astraInfoUsesFullestSnapshotWithoutMixingRotatingLists() = runBlocking {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val db = Room.inMemoryDatabaseBuilder(context, NoraRayDatabase::class.java).build()
        try {
            val rows = (1..100).map {
                "vless://00000000-0000-0000-0000-000000000000@server$it.example.com:443?security=tls#example"
            }
            val notice = "vless://info@notice.invalid:80#Status"
            var copyRows = rows.drop(1).take(78)
            val client = okhttp3.OkHttpClient.Builder().addInterceptor { chain ->
                val request = chain.request()
                val body = when {
                    request.header("X-Astra-Sub") == "copy" && request.url.queryParameter("raw") == "1" ->
                        (listOf(notice) + copyRows).joinToString("\n")
                    else -> (listOf(notice) + rows.take(79)).joinToString("\n")
                }
                okhttp3.Response.Builder().request(request).protocol(okhttp3.Protocol.HTTP_1_1)
                    .code(200).message("OK")
                    .body(body.toResponseBody()).build()
            }.build()
            val dao = db.v2RayDao()
            val repo = com.example.data.repository.ConfigRepository(
                dao, com.example.domain.parser.V2RayUriParser(), client,
                com.example.data.repository.SubscriptionQualityReporter(context, client)
            )
            assertTrue(repo.fetchAndImportSubscription("", "http://panel.example/sub/token").isFailure)
            val root = "https://panel.example/sub/token"
            val full = repo.fetchAndImportSubscription("", "$root/info").getOrThrow()
            assertEquals(79, full.addedConfigs.size)
            assertEquals("server1.example.com", full.addedConfigs.first().host)
            assertEquals("Status", dao.getSubscriptionByUrl(root)?.panelNotices)
            copyRows = rows.drop(1) + rows.first().replace("server1.", "replacement.")
            val refreshed = repo.fetchAndImportSubscription("", root).getOrThrow()
            assertEquals(100, refreshed.addedConfigs.size)
            assertTrue(refreshed.addedConfigs.any { it.host == "replacement.example.com" })
            assertFalse(refreshed.addedConfigs.any { it.host == "server1.example.com" })
            assertEquals(full.addedConfigs[1].id, refreshed.addedConfigs.first().id)
        } finally {
            db.close()
        }
    }

    @Test fun migratePhoneSchema() = migrate(true)
    @Test fun migrateProjectSchema() = migrate(false)

    private fun migrate(phone: Boolean) = runBlocking {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val name = "quality-test.db"
        context.deleteDatabase(name)
        val old = Room.databaseBuilder(context, NoraRayDatabase::class.java, name)
            .allowMainThreadQueries().build()
        val id = old.v2RayDao().upsertConfig(V2RayConfigEntity(
            remark = "kept", protocol = "vless", host = "example.test", port = 443,
            rawUri = "test", latencyMs = 123, isPinned = true
        ))
        val sql = old.openHelper.writableDatabase
        listOf("firstResponseMs", "worstMs", "transferMs").forEach {
            sql.execSQL("ALTER TABLE v2ray_configs DROP COLUMN $it")
        }
        sql.execSQL("DROP INDEX index_v2ray_configs_rawUri_subscriptionId")
        sql.execSQL("CREATE UNIQUE INDEX index_v2ray_configs_rawUri ON v2ray_configs(rawUri)")
        if (phone) {
            sql.execSQL("ALTER TABLE v2ray_configs DROP COLUMN countryCode")
            sql.execSQL("ALTER TABLE v2ray_configs DROP COLUMN isTunnel")
        } else {
            for (field in listOf("uploadBytes", "downloadBytes", "totalBytes", "expireAt")) {
                sql.execSQL("ALTER TABLE subscriptions DROP COLUMN $field")
            }
        }
        sql.execSQL("ALTER TABLE subscriptions DROP COLUMN panelNotices")
        sql.version = 6
        old.close()
        val db = Room.databaseBuilder(context, NoraRayDatabase::class.java, name)
            .addMigrations(AppModule.migrateTo8(6), AppModule.resetTunnelHints, AppModule.addPanelNotices).allowMainThreadQueries().build()
        try {
            val dao = db.v2RayDao()
            val original = requireNotNull(dao.getConfigById(id))
            assertTrue(original.isPinned)
            assertEquals(123, original.latencyMs)
            assertNull(original.transferMs)
            val entry = MetricBatchEntry(id, 95, 10, 0, 88, firstResponseMs = 501, worstMs = 190, transferMs = 698)
            dao.updateMetricsBatch(TargetService.GENERAL, listOf(entry), 1000)
            val result = requireNotNull(dao.getConfigById(id))
            assertEquals(501, result.firstResponseMs)
            assertEquals(190, result.worstMs)
            assertEquals(698, result.transferMs)
            assertEquals("kept", result.remark)
            dao.clearGeneralMetricsByIds(listOf(id))
            assertNull(dao.getConfigById(id)?.transferMs)
            val configs = (1..101).map { original.copy(id = 0, rawUri = "config-$it", isPinned = false) }
            val first = dao.syncSubscription("test1", "first", configs, 1000)
            dao.setPinned(first[1].id, true)
            val second = dao.syncSubscription("test2", "second", configs, 1000)
            assertEquals(101, second.size)
            assertNotEquals(first[0].id, second[0].id)
            val refreshed = dao.syncSubscription("test1", "first", configs.drop(1), 2000)
            assertEquals(100, refreshed.size)
            assertTrue(refreshed.first().isPinned)
            assertEquals(first[1].id, refreshed.first().id)
            assertNull(dao.getConfigById(first.first().id))
            assertEquals(101, dao.getSubscriptionByUrl("test2")?.configCount)
            assertEquals(100, dao.getSubscriptionByUrl("test1")?.configCount)
            val rename = configs[1].copy(rawUri = configs[1].rawUri + "#rename", remark = "renamed")
            val same = dao.syncSubscription("test1", "first", listOf(rename), 3000).single()
            assertEquals(first[1].id, same.id)
            assertTrue(same.isPinned)
            assertEquals("renamed", dao.getConfigById(same.id)?.remark)
            assertEquals(listOf(-1L), dao.insertConfigsChunked(listOf(original.copy(id = 0))))
        } finally {
            db.close()
            context.deleteDatabase(name)
        }
    }
}
