package com.example

import com.example.domain.ping.timedProbeNs
import com.example.domain.ping.transferTimeMs
import java.net.InetAddress
import java.net.ServerSocket
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import okhttp3.CipherSuite
import okhttp3.Handshake
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okhttp3.TlsVersion
import org.junit.Assert.*
import org.junit.Test

class ProbeTransportTest {
    private fun client(status: Int, bytes: ByteArray, type: String, tls: Boolean = true): OkHttpClient =
        OkHttpClient.Builder().addInterceptor { chain ->
            Response.Builder().request(chain.request()).protocol(Protocol.HTTP_1_1)
                .code(status).message("fixture").body(bytes.toResponseBody(type.toMediaType()))
                .apply {
                    if (tls) handshake(Handshake.get(TlsVersion.TLS_1_3,
                        CipherSuite.TLS_AES_128_GCM_SHA256, emptyList(), emptyList()))
                }.build()
        }.build()

    @Test fun acceptsCompleteTransferOnly() = runBlocking {
        val binary = "application/octet-stream"
        assertTrue(transferTimeMs(client(200, ByteArray(16384), binary), 3000) > 0)
        assertEquals(-1, transferTimeMs(client(200, ByteArray(16383), binary), 3000))
        assertEquals(-1, transferTimeMs(client(200, ByteArray(16384), binary, false), 3000))
        assertEquals(-1, transferTimeMs(client(200, ByteArray(16384), "text/html"), 3000))
        assertEquals(-1, transferTimeMs(client(302, ByteArray(16384), binary), 3000))
    }

    @Test fun validatesFallbackSignature() = runBlocking {
        val bytes = ByteArray(16384)
        assertEquals(-1, transferTimeMs(client(206, bytes, "image/webp"), 3000))
        "RIFF".toByteArray().copyInto(bytes)
        "WEBP".toByteArray().copyInto(bytes, 8)
        assertTrue(transferTimeMs(client(206, bytes, "image/webp"), 3000) > 0)
    }

    @Test fun cachedOrSynthetic204CannotBecomeLiveLatency() = runBlocking {
        val result = timedProbeNs(client(204, ByteArray(0), "text/plain"), "https://example.test/")
        assertNull(result)
    }

    @Test fun cancellingProbeClosesSocketBeforeReadTimeout() = runBlocking {
        ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use { listener ->
            listener.soTimeout = 4000
            val client = OkHttpClient.Builder().readTimeout(20, TimeUnit.SECONDS).build()
            val test = async(Dispatchers.IO) { timedProbeNs(client, "http://127.0.0.1:${listener.localPort}/") }
            withContext(Dispatchers.IO) { listener.accept() }.use {
                withTimeout(3000) { test.cancelAndJoin() }
                assertTrue(test.isCancelled)
            }
        }
    }
}
