package com.example.domain.parser

import android.net.Uri
import org.json.JSONArray
import org.json.JSONObject
import org.json.JSONTokener

// Only translate the remote route. Never run imported listener, routing or DNS rules.
internal fun xrayLinks(text: String): List<String> {
    if (text.length > 4 * 1024 * 1024) return emptyList()
    val root = runCatching { JSONTokener(text).nextValue() }.getOrNull()
    val profiles = when (root) {
        is JSONObject -> JSONArray().put(root)
        is JSONArray -> root
        else -> return emptyList()
    }
    val result = mutableListOf<String>()
    for (i in 0 until profiles.length()) {
        val profile = profiles.optJSONObject(i) ?: continue
        val out = profile.optJSONArray("outbounds") ?: JSONArray().put(profile)
        for (j in 0 until out.length()) {
            val route = out.optJSONObject(j) ?: continue
            if (route.optString("protocol") != "vless") continue
            val stream = route.optJSONObject("streamSettings") ?: continue
            if (stream.optString("security") != "tls" ||
                stream.optString("network") !in listOf("xhttp", "splithttp")) continue
            val x = stream.optJSONObject("xhttpSettings") ?: stream.optJSONObject("splithttpSettings") ?: continue
            val tls = stream.optJSONObject("tlsSettings") ?: JSONObject()
            val extra = x.optJSONObject("extra")
            if (x.has("extra") && extra == null || extra?.keys()?.asSequence()?.any { it.equals("downloadSettings", true) } == true) continue
            val nodes = route.optJSONObject("settings")?.optJSONArray("vnext") ?: continue
            for (n in 0 until nodes.length()) {
                val node = nodes.optJSONObject(n) ?: continue
                val host = node.optString("address").removeSurrounding("[", "]")
                if (!host.matches(Regex("[a-zA-Z0-9.:-]+"))) continue
                val address = if (':' in host) "[$host]" else host
                val port = node.optInt("port")
                if (port !in 1..65535) continue
                val users = node.optJSONArray("users") ?: continue
                for (u in 0 until users.length()) {
                    val user = users.optJSONObject(u) ?: continue
                    val id = user.optString("id")
                    if (id.isBlank()) continue
                    val params = linkedMapOf(
                        "type" to "xhttp", "security" to "tls",
                        "encryption" to user.optString("encryption", "none"), "flow" to user.optString("flow"),
                        "sni" to tls.optString("serverName").ifBlank { host },
                        "fp" to tls.optString("fingerprint"), "host" to x.optString("host"),
                        "mode" to x.optString("mode", "auto"), "path" to x.optString("path", "/")
                    )
                    tls.optJSONArray("alpn")?.let { a -> params["alpn"] = (0 until a.length()).joinToString(",") { a.optString(it) } }
                    if (extra != null) params["extra"] = extra.toString()
                    val query = params.filterValues { it.isNotBlank() }.entries.joinToString("&") { (k,v) -> "$k=${Uri.encode(v)}" }
                    val name = profile.optString("remarks").ifBlank { route.optString("tag", host) }
                    result.add("vless://${Uri.encode(id)}@$address:$port?$query#${Uri.encode(name)}")
                    if (result.size >= 4000) return result
                }
            }
        }
    }
    return result
}
