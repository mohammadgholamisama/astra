package com.example.service

import android.content.Context
import android.net.Uri
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.V2RayProtocol
import java.io.Closeable
import java.net.ServerSocket
import java.util.UUID
import java.util.concurrent.TimeUnit
import org.json.JSONArray
import org.json.JSONObject

/** One child per probe group or live tunnel. EOF also stops it if Android kills the app. */
internal class XrayBridge private constructor(
    private val child: Process,
    val routes: Map<Long, JSONObject>
) : Closeable {
    override fun close() {
        runCatching { child.outputStream.close() }
        child.destroy()
    }

    companion object {
        fun required(c: V2RayConfigEntity) = c.protocolEnum == V2RayProtocol.WIREGUARD ||
            c.protocolEnum == V2RayProtocol.VLESS &&
            (c.network in listOf("xhttp", "splithttp") ||
                c.security == "reality" && c.network in listOf("tcp", "raw"))

        internal fun outbound(c: V2RayConfigEntity): JSONObject {
            if (c.protocolEnum == V2RayProtocol.WIREGUARD) {
                val wg = com.example.domain.parser.WireGuardLink.parse(c.rawUri)
                val peer = JSONObject().put("endpoint", wg.endpoint).put("publicKey", wg.publicKey)
                    .put("allowedIPs", JSONArray(wg.allowed)).put("keepAlive", wg.keepAlive)
                wg.psk?.let { peer.put("preSharedKey", it) }
                val settings = JSONObject().put("secretKey", wg.privateKey)
                    .put("address", JSONArray(wg.addresses)).put("peers", JSONArray().put(peer))
                    .put("noKernelTun", true).put("workers", 2).put("mtu", wg.mtu)
                wg.reserved?.let { settings.put("reserved", JSONArray(it)) }
                return JSONObject().put("protocol", "wireguard").put("tag", "route-${c.id}")
                    .put("settings", settings)
            }
            require(c.protocolEnum == V2RayProtocol.VLESS && c.security in setOf("tls", "reality"))
            val uri = Uri.parse(c.rawUri)
            if (c.security == "reality") require(!uri.getQueryParameter("pbk").isNullOrBlank())
            fun param(name: String) = uri.getQueryParameter(name).orEmpty()
            val user = JSONObject().put("id", c.credential)
                .put("encryption", param("encryption").ifBlank { "none" })
                .put("flow", param("flow"))
            val node = JSONObject().put("address", c.host).put("port", c.port)
                .put("users", JSONArray().put(user))
            val split = c.network in listOf("xhttp", "splithttp")
            val stream = JSONObject().put("network", if (split) "xhttp" else "tcp")
                .put("security", c.security)
            if (split) {
                val settings = JSONObject().put("path", param("path").ifBlank { "/" })
                    .put("host", param("host")).put("mode", param("mode").ifBlank { "auto" })
                param("extra").takeIf { it.isNotBlank() }?.let {
                    val extra = JSONObject(it)
                    // A second transport could override the verified outer TLS settings.
                    require(extra.keys().asSequence().none { key -> key.equals("downloadSettings", true) })
                    settings.put("extra", extra)
                }
                stream.put("xhttpSettings", settings)
            }
            val tls = JSONObject().put("serverName", c.sni.ifBlank { c.host })
                .put("fingerprint", param("fp").ifBlank { "chrome" })
            when (c.security) {
                "reality" -> stream.put("realitySettings", tls.put("publicKey", param("pbk"))
                    .put("shortId", param("sid")).put("spiderX", param("spx")))
                "tls" -> {
                    if (param("alpn").isNotBlank()) tls.put("alpn", JSONArray(param("alpn").split(',')))
                    stream.put("tlsSettings", tls)
                }
            }
            return JSONObject().put("tag", "route-${c.id}").put("protocol", "vless")
                .put("settings", JSONObject().put("vnext", JSONArray().put(node)))
                .put("streamSettings", stream)
        }

        fun start(context: Context, configs: List<V2RayConfigEntity>): XrayBridge? {
            val targets = configs.filter { required(it) &&
                (it.protocolEnum == V2RayProtocol.WIREGUARD || it.security in setOf("tls", "reality")) }
            if (targets.isEmpty()) return null
            val inputs = JSONArray()
            val outputs = JSONArray()
            val rules = JSONArray()
            val sockets = mutableListOf<ServerSocket>()
            val routes = try {
                targets.associate { c ->
                    val port = ServerSocket(0, 1, java.net.InetAddress.getByName("127.0.0.1"))
                        .also(sockets::add).localPort
                    val secret = UUID.randomUUID().toString()
                    val account = JSONObject().put("user", "app").put("pass", secret)
                    val settings = JSONObject().put("auth", "password").put("udp", true)
                        .put("accounts", JSONArray().put(account))
                    val tag = "route-${c.id}"
                    inputs.put(JSONObject().put("tag", tag).put("protocol", "socks")
                        .put("listen", "127.0.0.1").put("port", port).put("settings", settings))
                    outputs.put(outbound(c))
                    rules.put(JSONObject().put("type", "field").put("inboundTag", JSONArray().put(tag))
                        .put("outboundTag", tag))
                    c.id to JSONObject().put("type", "socks").put("server", "127.0.0.1")
                        .put("server_port", port).put("version", "5")
                        .put("username", "app").put("password", secret)
                }
            } finally {
                sockets.forEach { it.close() }
            }
            val json = JSONObject().put("log", JSONObject().put("loglevel", "none"))
                .put("inbounds", inputs).put("outbounds", outputs)
                .put("routing", JSONObject().put("rules", rules))
            val process = ProcessBuilder(context.applicationInfo.nativeLibraryDir + "/libvpluscore.so")
                .redirectErrorStream(true).start()
            try {
                process.outputStream.write((json.toString() + "\n").toByteArray())
                process.outputStream.flush()
                val ready = java.util.concurrent.FutureTask {
                    process.inputStream.bufferedReader().readLine() == "ready"
                }
                kotlin.concurrent.thread(isDaemon = true) { ready.run() }
                check(ready.get(5, TimeUnit.SECONDS)) { "Xray startup failed" }
                return XrayBridge(process, routes)
            } catch (e: Exception) {
                process.destroy()
                throw e
            }
        }
    }
}
