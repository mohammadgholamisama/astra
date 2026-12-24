package com.example

import android.content.Context
import com.example.data.repository.trustedFeed
import com.example.data.repository.reliableRun
import okhttp3.HttpUrl.Companion.toHttpUrl
import androidx.test.core.app.ApplicationProvider
import com.example.data.repository.QualityGrant
import com.example.data.repository.SubscriptionQualityReporter
import com.example.data.repository.readQualityFeed
import com.example.domain.parser.V2RayUriParser
import com.example.domain.ping.RealDelayMeasurement
import com.example.domain.ping.withTransfer
import com.example.service.XrayBridge
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.ResponseBody.Companion.toResponseBody
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.util.concurrent.atomic.AtomicInteger

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class BridgeAndReportTest {
    @Test fun legacyOptInNeverEnablesReportsAndRevocationErasesIdentifiers() {
        val ctx = ApplicationProvider.getApplicationContext<Context>()
        val prefs = ctx.getSharedPreferences("astra_subscription_quality", Context.MODE_PRIVATE)
        prefs.edit().clear().putBoolean("quality_network_opt_in", true).putString("device", "legacy").apply()
        val reporter = SubscriptionQualityReporter(ctx, okhttp3.OkHttpClient())
        assertFalse(reporter.allowed)
        assertFalse(reporter.decided)
        assertFalse(prefs.contains("device"))
        reporter.setConsent(true)
        val first = prefs.getString("device", null)
        assertNotNull(first)
        reporter.setConsent(false)
        assertFalse(reporter.allowed)
        assertTrue(reporter.decided)
        assertFalse(prefs.contains("device"))
        reporter.setConsent(true)
        assertNotEquals(first, prefs.getString("device", null))
    }

    @Test fun plaintextCannotConnectOrProbeAndTlsCannotBeBypassed() {
        val builder = com.example.service.SingBoxConfigBuilder()
        fun parse(query: String) = V2RayUriParser().parseBulkText(
            "vless://00000000-0000-0000-0000-000000000000@node.example:443?$query#test"
        ).parsed.single()
        val plain = parse("security=none").copy(id = 1)
        val secure = parse("security=tls&allowInsecure=1&skip-cert-verify=true").copy(id = 2)
        assertNull(builder.buildProxyOutbound(plain, "test"))
        assertTrue(runCatching { builder.build(plain) }.isFailure)
        assertFalse(builder.buildProxyOutbound(secure, "test")!!.getJSONObject("tls").getBoolean("insecure"))
        assertEquals(setOf(2L), builder.buildBatchProbeConfig(listOf(plain to 10801, secure to 10802)).second)
        assertTrue(runCatching { XrayBridge.outbound(parse("security=none&type=xhttp")) }.isFailure)
        assertTrue(runCatching {
            XrayBridge.outbound(parse("security=tls&type=xhttp&extra=%7B%22downloadSettings%22%3A%7B%7D%7D"))
        }.isFailure)
        val ss = plain.copy(protocol = "SHADOWSOCKS", credential = "none:secret")
        assertNull(builder.buildProxyOutbound(ss, "test"))
        assertNotNull(builder.buildProxyOutbound(ss.copy(credential = "aes-256-gcm:secret"), "test"))
        assertNull(builder.buildProxyOutbound(plain.copy(protocol = "TROJAN"), "test"))
        val vmess = plain.copy(protocol = "VMESS", rawUri = "vmess://test?encryption=zero")
        assertNull(builder.buildProxyOutbound(vmess, "test"))
        assertNotNull(builder.buildProxyOutbound(vmess.copy(rawUri = "vmess://test?encryption=auto"), "test"))
    }

    @Test fun reportsOnlyAfterFinish() = runBlocking {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val report = CompletableDeferred<JSONObject>()
        val calls = AtomicInteger()
        val client = okhttp3.OkHttpClient.Builder().addInterceptor { chain ->
            val request = chain.request()
            val buffer = okio.Buffer()
            checkNotNull(request.body).writeTo(buffer)
            calls.incrementAndGet()
            report.complete(JSONObject(buffer.readUtf8()))
            okhttp3.Response.Builder().request(request).protocol(okhttp3.Protocol.HTTP_1_1)
                .code(403).message("Forbidden").body("".toResponseBody()).build()
        }.build()
        val reporter = SubscriptionQualityReporter(context, client)
        reporter.setConsent(true)
        val expiry = System.currentTimeMillis() / 1000 + 300
        val grant = checkNotNull(QualityGrant.parse("https://panel.example/api/v1/sub-quality",
            "${"1".repeat(32)}.$expiry.${"2".repeat(64)}"))
        val link = "vless://00000000-0000-0000-0000-000000000000@node.example:443?security=tls#example"
        val proof = "ZW5kcG9pbnQ.${"a".repeat(32)}"
        val feed = readQualityFeed(android.util.Base64.encodeToString(
            "$link~astra-q2.$proof".toByteArray(), android.util.Base64.NO_WRAP))
        val config = V2RayUriParser().parseBulkText(feed.body, subscriptionId = 987L).parsed.single()
        reporter.setGrant(987L, grant, feed.proofs)
        try {
            val run = checkNotNull(reporter.beginRun(listOf(config)))
            val measurement = RealDelayMeasurement(70, 3, 0, 100).withTransfer(100, 120)
            assertTrue(measurement.transferMs!! > 0)
            run.record(config.id, measurement)
            delay(100)
            assertEquals(0, calls.get())
            run.finish()
            val sample = withTimeout(6500) { report.await() }.getJSONArray("samples").getJSONObject(0)
            assertEquals(70, sample.getInt("ping_ms"))
            assertEquals(0, sample.getInt("loss_pct"))
            assertFalse(sample.has("transfer_ms"))
            run.finish()
            assertEquals(1, calls.get())
        } finally {
            reporter.setGrant(987L, null)
        }
    }

    @Test fun fourGoodRoutesOutOfOneHundredNeverUpload() = runBlocking {
        val calls = AtomicInteger()
        val client = okhttp3.OkHttpClient.Builder().addInterceptor { chain ->
            calls.incrementAndGet()
            okhttp3.Response.Builder().request(chain.request()).protocol(okhttp3.Protocol.HTTP_1_1)
                .code(200).message("OK").body("".toResponseBody()).build()
        }.build()
        val reporter = SubscriptionQualityReporter(ApplicationProvider.getApplicationContext(), client)
        reporter.setConsent(true)
        val expiry = System.currentTimeMillis() / 1000 + 300
        val grant = checkNotNull(QualityGrant.parse("https://panel.example/api/v1/sub-quality",
            "${"1".repeat(32)}.$expiry.${"2".repeat(64)}"))
        val links = (1..100).joinToString("\n") {
            "vless://00000000-0000-0000-0000-000000000000@node$it.example:443?security=tls#example~astra-q2.ZW5kcG9pbnQ.${"a".repeat(32)}"
        }
        val feed = readQualityFeed(android.util.Base64.encodeToString(links.toByteArray(), android.util.Base64.NO_WRAP))
        val configs = V2RayUriParser().parseBulkText(feed.body, subscriptionId = 988L).parsed
            .mapIndexed { i, c -> c.copy(id = i.toLong()) }
        assertEquals(100, configs.size)
        reporter.setGrant(988L, grant, feed.proofs)
        try {
            val run = checkNotNull(reporter.beginRun(configs))
            configs.forEach { c ->
                run.record(c.id, if (c.id < 4) RealDelayMeasurement(70, 3, 0, 100, transferMs = 80)
                    else RealDelayMeasurement(-1, null, 100, 0))
            }
            run.finish()
            delay(500)
            assertEquals(0, calls.get())
        } finally {
            reporter.setGrant(988L, null)
        }
    }

    @Test fun rejectUnrelatedFeedsAndPoorRuns() {
        assertTrue(trustedFeed("https://sub.vokqem.ir/sub/example".toHttpUrl()))
        assertFalse(trustedFeed("https://sub.vokqem.ir.example.org/sub/x".toHttpUrl()))
        assertFalse(trustedFeed("http://sub.vokqem.ir/sub/x".toHttpUrl()))
        assertFalse(trustedFeed("https://de.djkala.icu:2083/sub/x".toHttpUrl()))
        for (n in listOf(0, 3, 4, 19)) assertFalse(reliableRun(100, n))
        assertTrue(reliableRun(100, 20))
    }

    @Test fun wireGuardSubscriptionPreservesKeysAndRoutes() {
        val key = android.util.Base64.encodeToString(ByteArray(32) { -5 }, android.util.Base64.NO_WRAP)
        val rows = (1..5).joinToString("\n") {
            "wireguard://${android.net.Uri.encode(key)}@example.org:110$it?address=10.0.0.2%2F32&publickey=$key&presharedkey=$key&allowedips=0.0.0.0%2F0%2C%3A%3A%2F0#sample"
        }
        val encoded = android.util.Base64.encodeToString(rows.toByteArray(), android.util.Base64.NO_WRAP)
        val configs = V2RayUriParser().parseBulkText(encoded).parsed
        assertEquals(5, configs.size)
        val config = configs.first()
        assertTrue(XrayBridge.required(config))
        val settings = XrayBridge.outbound(config).getJSONObject("settings")
        val peer = settings.getJSONArray("peers").getJSONObject(0)
        assertEquals(key, peer.getString("preSharedKey"))
        assertEquals("example.org:1101", peer.getString("endpoint"))
        assertEquals(2, peer.getJSONArray("allowedIPs").length())
    }

    @Test fun xhttpKeepsTransportAndMode() {
        val link = "vless://00000000-0000-0000-0000-000000000000@node.example:443?security=tls&type=xhttp&mode=packet-up&path=%2Fx#example"
        val config = V2RayUriParser().parseBulkText(link).parsed.single()
        assertTrue(XrayBridge.required(config))
        val stream = XrayBridge.outbound(config).getJSONObject("streamSettings")
        assertEquals("xhttp", stream.getString("network"))
        val settings = stream.getJSONObject("xhttpSettings")
        assertEquals("packet-up", settings.getString("mode"))
        assertEquals("/x", settings.getString("path"))
    }

    @Test fun xrayProfileKeepsTlsAndPaddingWithoutImportingListeners() {
        val json = """{"remarks":"🇩🇪 Germany4 🇮🇷","inbounds":[{"protocol":"socks","port":10808}],"outbounds":[{"protocol":"vless","settings":{"vnext":[{"address":"node.example.org","port":2083,"users":[{"id":"00000000-0000-4000-8000-000000000001","encryption":"none"}]}]},"streamSettings":{"security":"tls","network":"xhttp","tlsSettings":{"serverName":"tls.example.org","fingerprint":"firefox"},"xhttpSettings":{"mode":"stream-up","path":"/a?b=1&c=2","host":"front.example.org","extra":{"xPaddingBytes":"100-1000","xPaddingObfsMode":true}}}},{"protocol":"freedom"},{"protocol":"blackhole"}]}"""
        val parser = V2RayUriParser()
        val cfg = parser.analyzeSmartInput(json).directConfigs.single()
        assertEquals("🇩🇪 Germany4 🇮🇷", cfg.remark)
        assertEquals(2083, cfg.port)
        val b64 = android.util.Base64.encodeToString(json.toByteArray(), android.util.Base64.NO_WRAP)
        assertEquals(cfg.rawUri, parser.parseBulkText(b64).parsed.single().rawUri)
        assertEquals(1, parser.parseBulkText("[$json,$json]").parsed.size)
        assertTrue(parser.analyzeSmartInput(json.replace("tls","none")).directConfigs.isEmpty())
        val stream = XrayBridge.outbound(cfg).getJSONObject("streamSettings")
        assertEquals("firefox", stream.getJSONObject("tlsSettings").getString("fingerprint"))
        assertEquals("tls.example.org", cfg.sni)
        val x = stream.getJSONObject("xhttpSettings")
        assertEquals("front.example.org", x.getString("host"))
        assertEquals("stream-up", x.getString("mode"))
        assertEquals("/a?b=1&c=2", x.getString("path"))
        assertTrue(x.getJSONObject("extra").getBoolean("xPaddingObfsMode"))
        assertEquals("100-1000", x.getJSONObject("extra").getString("xPaddingBytes"))
    }
}
