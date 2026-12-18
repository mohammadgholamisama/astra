package com.example.service

import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.ConnectionMode
import com.example.data.model.V2RayProtocol
import com.example.domain.geo.ServerGeoResolver
import com.example.domain.parser.decodeBase64Flexible
import java.net.URLDecoder
import javax.inject.Inject
import javax.inject.Singleton
import org.json.JSONArray
import org.json.JSONObject

/**
 * Generates strict sing-box 1.13 JSON configurations for:
 * 1) Full-device VPN tunneling (TUN + encrypted-in-tunnel DNS + VLESS/Reality/VMess/Trojan/SS).
 * 2) Isolated zero-TUN multi-outbound HTTP proxy probing for TRUE end-to-end Real Delay testing.
 */
@Singleton
class SingBoxConfigBuilder @Inject constructor() {

    companion object {
        private val VALID_UTLS_FINGERPRINTS = setOf(
            "chrome", "firefox", "edge", "safari", "360", "qq", "ios", "android", "random", "randomized"
        )
    }

    /**
     * Full VPN / Proxy configuration:
     * - [ConnectionMode.TUN_AND_PROXY]: Enables BOTH full-device TUN inbound AND local SOCKS5/HTTP mixed proxy.
     * - [ConnectionMode.PROXY_ONLY]: Enables ONLY the local SOCKS5/HTTP mixed proxy (no TUN interface).
     * When [localHealthPort] > 0, exposes a loopback-only health inbound routed through "proxy".
     */
    fun build(
        config: V2RayConfigEntity,
        connectionMode: ConnectionMode = ConnectionMode.TUN_AND_PROXY,
        localProxyPort: Int = 10808,
        localHealthPort: Int = 0,
        bridgeRoute: JSONObject? = null
    ): String {
        val outbound = bridgeRoute?.put("tag", "proxy") ?: buildProxyOutbound(config, tag = "proxy")
            ?: throw IllegalArgumentException("Unsupported or malformed server config")

        val includeTun = connectionMode == ConnectionMode.TUN_AND_PROXY

        val root = JSONObject().apply {
            put("log", JSONObject().apply {
                put("disabled", false)
                put("level", "warn")
                put("timestamp", true)
            })

            put("dns", JSONObject().apply {
                put("servers", JSONArray().apply {
                    // Use a fixed bootstrap address with hostname verification inside the proxy.
                    put(JSONObject().apply {
                        put("tag", "dns-remote")
                        put("type", "https")
                        put("server", "8.8.8.8")
                        put("server_port", 443)
                        put("path", "/dns-query")
                        put("tls", JSONObject().apply {
                            put("enabled", true)
                            put("server_name", "dns.google")
                        })
                        put("detour", "proxy")
                    })
                    // Physical non-VPN local DNS used ONLY for resolving the V2Ray server's own domain
                    put(JSONObject().apply {
                        put("tag", "dns-direct")
                        put("type", "local")
                    })
                })
                if (includeTun) {
                    put("rules", JSONArray().put(JSONObject().apply {
                        // Match the IPv4 TUN without changing bootstrap DNS for the proxy itself.
                        put("inbound", JSONArray().put("tun-in"))
                        put("query_type", JSONArray(listOf("AAAA", "HTTPS", "SVCB")))
                        put("action", "predefined")
                        put("rcode", "NOERROR")
                    }))
                }
                put("final", "dns-remote")
                put("strategy", "prefer_ipv4")
                put("independent_cache", true)
            })

            put("inbounds", JSONArray().apply {
                if (includeTun) {
                    put(JSONObject().apply {
                        put("type", "tun")
                        put("tag", "tun-in")
                        // Do NOT hardcode interface_name on Android: sing-tun adopts the actual kernel tun fd name
                        put("address", JSONArray().apply {
                            put("172.19.0.1/30")
                        })
                        put("mtu", 1280)
                        put("auto_route", true)
                        put("strict_route", false)
                        put("stack", "gvisor")
                        put("endpoint_independent_nat", true)
                        put("udp_timeout", "5m")
                    })
                }
                if (localProxyPort in 1024..65535) {
                    put(JSONObject().apply {
                        put("type", "mixed")
                        put("tag", "mixed-in")
                        put("listen", "127.0.0.1")
                        put("listen_port", localProxyPort)
                    })
                }
                if (localHealthPort in 1024..65535) {
                    put(JSONObject().apply {
                        put("type", "mixed")
                        put("tag", "health-http-in")
                        put("listen", "127.0.0.1")
                        put("listen_port", localHealthPort)
                    })
                }
            })

            put("outbounds", JSONArray().apply {
                put(outbound)
                put(JSONObject().apply {
                    put("type", "direct")
                    put("tag", "direct")
                })
            })

            put("route", JSONObject().apply {
                put("auto_detect_interface", includeTun)
                put("default_domain_resolver", "dns-direct")
                put("rules", JSONArray().apply {
                    put(JSONObject().apply {
                        put("port", 53)
                        put("action", "hijack-dns")
                    })
                    // Reject TUN UDP/443 before sniffing so browsers get an immediate
                    // port-unreachable response and can retry HTTPS over TCP.
                    if (includeTun) put(JSONObject().apply {
                        put("inbound", JSONArray().put("tun-in"))
                        put("network", "udp")
                        put("port", 443)
                        put("action", "reject")
                        put("method", "default")
                        put("no_drop", true)
                    })
                    put(JSONObject().apply {
                        put("action", "sniff")
                    })
                    put(JSONObject().apply {
                        put("protocol", "dns")
                        put("action", "hijack-dns")
                    })
                    put(JSONObject().apply {
                        put("ip_is_private", true)
                        put("outbound", "direct")
                    })
                })
                put("final", "proxy")
            })
        }

        return root.toString()
    }

    /**
     * Zero-TUN batch probe configuration:
     * Binds one lightweight loopback HTTP inbound ("in_<configId>") on 127.0.0.1:<port> per config
     * and routes it directly to its dedicated V2Ray outbound ("out_<configId>") via inbound tag matching.
     * Eliminates HTTP 407 Proxy-Authorization failures and overhead completely!
     */
    fun buildBatchProbeConfig(
        entries: List<Pair<V2RayConfigEntity, Int>>,
        routes: Map<Long, JSONObject> = emptyMap()
    ): Pair<String, Set<Long>> {
        val inboundsArray = JSONArray()
        val outboundsArray = JSONArray()
        val rulesArray = JSONArray()
        val includedIds = linkedSetOf<Long>()

        for ((config, port) in entries) {
            if (port !in 1024..65535) continue
            val inTag = "in_${config.id}"
            val outTag = "out_${config.id}"
            val outbound = routes[config.id]?.put("tag", outTag) ?: buildProxyOutbound(config, tag = outTag) ?: continue
            includedIds.add(config.id)

            inboundsArray.put(JSONObject().apply {
                put("type", "mixed")
                put("tag", inTag)
                put("listen", "127.0.0.1")
                put("listen_port", port)
            })
            outboundsArray.put(outbound)
            rulesArray.put(JSONObject().apply {
                put("inbound", JSONArray().put(inTag))
                put("outbound", outTag)
            })
        }

        outboundsArray.put(JSONObject().apply {
            put("type", "direct")
            put("tag", "direct")
        })

        val root = JSONObject().apply {
            put("log", JSONObject().apply {
                put("disabled", true)
                put("level", "error")
            })
            put("dns", JSONObject().apply {
                put("servers", JSONArray().apply {
                    put(JSONObject().apply {
                        put("tag", "dns-direct")
                        put("type", "local")
                    })
                })
                put("final", "dns-direct")
                put("strategy", "prefer_ipv4")
            })
            put("inbounds", inboundsArray)
            put("outbounds", outboundsArray)
            put("route", JSONObject().apply {
                put("auto_detect_interface", true)
                put("default_domain_resolver", "dns-direct")
                rulesArray.put(JSONObject().put("action", "reject"))
                put("rules", rulesArray)
                put("final", "direct")
            })
        }

        return root.toString() to includedIds
    }

    fun buildProxyOutbound(config: V2RayConfigEntity, tag: String): JSONObject? {
        if (config.network in listOf("xhttp", "splithttp")) return null
        if (config.host.isBlank() || config.port !in 1..65535) return null
        return runCatching {
            val outbound = when (config.protocolEnum) {
                V2RayProtocol.WIREGUARD -> return null
                V2RayProtocol.VLESS -> buildVlessOutbound(config, tag)
                V2RayProtocol.VMESS -> buildVmessOutbound(config, tag)
                V2RayProtocol.TROJAN -> buildTrojanOutbound(config, tag)
                V2RayProtocol.SHADOWSOCKS -> buildShadowsocksOutbound(config, tag)
            }
            outbound?.apply {
                // Rock-solid mobile/carrier NAT keep-alive & fast connect timeout for Direct & Cloudflare servers
                put("connect_timeout", "8s")
                put("tcp_keep_alive", "15s")
                put("tcp_keep_alive_interval", "10s")
                put("udp_fragment", true)
                put("domain_resolver", "dns-direct")
            }
        }.getOrNull()
    }

    private fun buildVlessOutbound(config: V2RayConfigEntity, tag: String): JSONObject? {
        val uuid = config.credential.trim()
        if (uuid.isEmpty()) return null

        val params = parseQueryParams(config.rawUri)
        val security = params["security"]?.lowercase()?.takeIf { it.isNotBlank() }
            ?: config.security.lowercase()
        val network = params["type"]?.lowercase()?.takeIf { it.isNotBlank() }
            ?: config.network.lowercase()
        val sni = params["sni"]?.takeIf { it.isNotBlank() }
            ?: params["host"]?.takeIf { it.isNotBlank() }
            ?: config.sni.ifBlank { config.host }
        val hostHeader = params["host"]?.takeIf { it.isNotBlank() }
            ?: config.sni.takeIf { it.isNotBlank() }
            ?: sni.takeIf { it.isNotBlank() && !isIpAddress(it) }.orEmpty()
        val path = params["path"]?.takeIf { it.isNotBlank() } ?: config.path
        val serviceName = params["servicename"]?.takeIf { it.isNotBlank() } ?: path
        val headerType = params["headertype"]?.lowercase().orEmpty()
        val rawFlow = params["flow"]?.trim().orEmpty()
        val fp = normalizeFingerprint(params["fp"])
        val pbk = params["pbk"]?.trim().orEmpty()
        val sid = params["sid"]?.trim().orEmpty()
        val alpn = params["alpn"]?.trim().orEmpty()
        val insecure = isInsecureParam(params)

        val hasTlsSecurity = security == "tls" || security == "reality" || security == "xtls"
        // sing-box rejects "xtls-rprx-vision-udp443", rejects flow on non-TCP transports, and rejects flow without TLS
        val normalizedFlow = when {
            !hasTlsSecurity -> ""
            network.isNotEmpty() && network != "tcp" && network != "raw" -> ""
            rawFlow.startsWith("xtls-rprx-vision", ignoreCase = true) -> "xtls-rprx-vision"
            else -> ""
        }

        if (security == "reality" && pbk.isBlank()) return null

        return JSONObject().apply {
            put("type", "vless")
            put("tag", tag)
            put("server", config.host.trim())
            put("server_port", config.port)
            put("uuid", uuid)
            if (normalizedFlow.isNotEmpty()) {
                put("flow", normalizedFlow)
            }
            put("packet_encoding", "xudp")

            buildTlsObject(
                security = security,
                serverName = sni,
                hostHeader = hostHeader,
                hostFallback = config.host,
                network = network,
                fingerprint = fp,
                alpn = alpn,
                insecure = insecure,
                realityPublicKey = pbk,
                realityShortId = sid
            )?.let { put("tls", it) }

            buildTransportObject(
                network = network,
                hostHeader = hostHeader,
                path = path,
                serviceName = serviceName,
                headerType = headerType
            )?.let { put("transport", it) }
        }
    }

    private fun buildTrojanOutbound(config: V2RayConfigEntity, tag: String): JSONObject? {
        val password = decodeUrl(config.credential.trim())
        if (password.isEmpty()) return null

        val params = parseQueryParams(config.rawUri)
        val security = params["security"]?.lowercase()?.takeIf { it.isNotBlank() }
            ?: config.security.lowercase().ifBlank { "tls" }
        val network = params["type"]?.lowercase()?.takeIf { it.isNotBlank() }
            ?: config.network.lowercase()
        val sni = params["sni"]?.takeIf { it.isNotBlank() }
            ?: params["host"]?.takeIf { it.isNotBlank() }
            ?: config.sni.ifBlank { config.host }
        val hostHeader = params["host"]?.takeIf { it.isNotBlank() }
            ?: config.sni.takeIf { it.isNotBlank() }
            ?: sni.takeIf { it.isNotBlank() && !isIpAddress(it) }.orEmpty()
        val path = params["path"]?.takeIf { it.isNotBlank() } ?: config.path
        val serviceName = params["servicename"]?.takeIf { it.isNotBlank() } ?: path
        val headerType = params["headertype"]?.lowercase().orEmpty()
        val fp = normalizeFingerprint(params["fp"])
        val pbk = params["pbk"]?.trim().orEmpty()
        val sid = params["sid"]?.trim().orEmpty()
        val alpn = params["alpn"]?.trim().orEmpty()
        val insecure = isInsecureParam(params)

        if (security == "reality" && pbk.isBlank()) return null

        return JSONObject().apply {
            put("type", "trojan")
            put("tag", tag)
            put("server", config.host.trim())
            put("server_port", config.port)
            put("password", password)

            buildTlsObject(
                security = security,
                serverName = sni,
                hostHeader = hostHeader,
                hostFallback = config.host,
                network = network,
                fingerprint = fp,
                alpn = alpn,
                insecure = insecure,
                realityPublicKey = pbk,
                realityShortId = sid
            )?.let { put("tls", it) }

            buildTransportObject(
                network = network,
                hostHeader = hostHeader,
                path = path,
                serviceName = serviceName,
                headerType = headerType
            )?.let { put("transport", it) }
        }
    }

    private fun buildVmessOutbound(config: V2RayConfigEntity, tag: String): JSONObject? {
        val rawObj = parseVmessJson(config.rawUri)
        val params = if (rawObj == null) parseQueryParams(config.rawUri) else emptyMap()
        val uuid = rawObj?.optString("id")?.takeIf { it.isNotBlank() } ?: config.credential.trim()
        if (uuid.isEmpty()) return null

        val alterId = rawObj?.optString("aid")?.toIntOrNull()
            ?: rawObj?.optInt("aid", 0)
            ?: params["aid"]?.toIntOrNull()
            ?: 0
        val rawCipher = rawObj?.optString("scy")?.trim()?.lowercase()
            ?.takeIf { it.isNotBlank() }
            ?: params["encryption"]?.trim()?.lowercase().orEmpty()
        val cipher = when (rawCipher) {
            "auto", "none", "zero", "aes-128-gcm", "chacha20-poly1305" -> rawCipher
            else -> "auto"
        }
        val network = rawObj?.optString("net")?.lowercase()?.takeIf { it.isNotBlank() }
            ?: params["type"]?.lowercase()?.takeIf { it.isNotBlank() }
            ?: config.network.lowercase()
        val tlsRaw = rawObj?.optString("tls")?.lowercase()?.takeIf { it.isNotBlank() }
            ?: params["security"]?.lowercase()?.takeIf { it.isNotBlank() }
            ?: config.security.lowercase()
        val sni = rawObj?.optString("sni")?.takeIf { it.isNotBlank() }
            ?: rawObj?.optString("host")?.takeIf { it.isNotBlank() }
            ?: params["sni"]?.takeIf { it.isNotBlank() }
            ?: params["host"]?.takeIf { it.isNotBlank() }
            ?: config.sni.ifBlank { config.host }
        val hostHeader = rawObj?.optString("host")?.takeIf { it.isNotBlank() }
            ?: params["host"]?.takeIf { it.isNotBlank() }
            ?: config.sni.takeIf { it.isNotBlank() }
            ?: sni.takeIf { it.isNotBlank() && !isIpAddress(it) }.orEmpty()
        val path = rawObj?.optString("path")?.takeIf { it.isNotBlank() }
            ?: params["path"]?.takeIf { it.isNotBlank() }
            ?: config.path
        val headerType = rawObj?.optString("type")?.lowercase()?.takeIf { it.isNotBlank() }
            ?: params["headertype"]?.lowercase().orEmpty()
        val fp = normalizeFingerprint(rawObj?.optString("fp")?.takeIf { it.isNotBlank() } ?: params["fp"])
        val alpn = rawObj?.optString("alpn")?.trim()?.takeIf { it.isNotBlank() }
            ?: params["alpn"]?.trim().orEmpty()
        val insecure = rawObj?.optString("skip-cert-verify") == "true" ||
            rawObj?.optBoolean("allowInsecure", false) == true ||
            isInsecureParam(params)

        return JSONObject().apply {
            put("type", "vmess")
            put("tag", tag)
            put("server", config.host.trim())
            put("server_port", config.port)
            put("uuid", uuid)
            put("security", cipher)
            put("alter_id", alterId.coerceAtLeast(0))
            put("packet_encoding", "xudp")

            buildTlsObject(
                security = tlsRaw,
                serverName = sni,
                hostHeader = hostHeader,
                hostFallback = config.host,
                network = network,
                fingerprint = fp,
                alpn = alpn,
                insecure = insecure,
                realityPublicKey = "",
                realityShortId = ""
            )?.let { put("tls", it) }

            buildTransportObject(
                network = network,
                hostHeader = hostHeader,
                path = path,
                serviceName = path,
                headerType = headerType
            )?.let { put("transport", it) }
        }
    }

    private fun buildShadowsocksOutbound(config: V2RayConfigEntity, tag: String): JSONObject? {
        val cred = config.credential.trim()
        val colonIdx = cred.indexOf(':')
        val method = if (colonIdx > 0) cred.substring(0, colonIdx).trim().lowercase() else "chacha20-ietf-poly1305"
        val password = if (colonIdx > 0) cred.substring(colonIdx + 1) else cred
        if (password.isEmpty()) return null

        val supportedMethods = setOf(
            "2022-blake3-aes-128-gcm",
            "2022-blake3-aes-256-gcm",
            "2022-blake3-chacha20-poly1305",
            "aes-128-gcm",
            "aes-192-gcm",
            "aes-256-gcm",
            "chacha20-ietf-poly1305",
            "xchacha20-ietf-poly1305",
            "aes-128-ctr",
            "aes-192-ctr",
            "aes-256-ctr",
            "aes-128-cfb",
            "aes-192-cfb",
            "aes-256-cfb",
            "rc4-md5",
            "chacha20-ietf",
            "xchacha20",
            "none"
        )
        if (method !in supportedMethods) return null

        return JSONObject().apply {
            put("type", "shadowsocks")
            put("tag", tag)
            put("server", config.host.trim())
            put("server_port", config.port)
            put("method", method)
            put("password", password)
        }
    }

    private fun buildTlsObject(
        security: String,
        serverName: String,
        hostHeader: String,
        hostFallback: String,
        network: String,
        fingerprint: String,
        alpn: String,
        insecure: Boolean,
        realityPublicKey: String,
        realityShortId: String
    ): JSONObject? {
        val isReality = security == "reality"
        val isTls = security == "tls" || security == "xtls" || security == "true" || security == "1" || isReality
        if (!isTls) return null

        val effectiveSni = serverName.trim().ifBlank { hostFallback.trim() }
        val hasDomainSni = effectiveSni.isNotEmpty() && !isIpAddress(effectiveSni)
        val isWsLike = network == "ws" || network == "httpupgrade" || network == "xhttp" || network == "splithttp"

        return JSONObject().apply {
            put("enabled", true)
            if (hasDomainSni) {
                put("server_name", effectiveSni)
            }
            // Only apply TLS ClientHello SNI fragmentation on non-Iran foreign hosts where ISP DPI exists;
            // races unfragmented TLS after 200ms so both DPI-filtered Direct/Cloudflare & strict servers connect fast!
            if (!isReality) {
                put("insecure", true)
                if (hasDomainSni && !ServerGeoResolver.isIranHostStatic(hostFallback)) {
                    put("fragment", true)
                    put("fragment_fallback_delay", "200ms")
                }
            }
            if (!isReality) {
                val alpnList = when {
                    isWsLike -> listOf("http/1.1")
                    network == "grpc" -> listOf("h2")
                    alpn.isNotBlank() -> alpn.split(',').map { it.trim() }.filter { it.isNotEmpty() }
                    else -> emptyList()
                }
                if (alpnList.isNotEmpty()) {
                    put("alpn", JSONArray(alpnList))
                }
            }
            // Default uTLS to "chrome" on Reality & domain-SNI TLS configs (unless fp=none was explicitly set)
            // so Cloudflare & Direct TLS servers never get DPI-blocked for Go's raw crypto/tls JA3 fingerprint!
            val effectiveFp = when {
                fingerprint == "none" -> ""
                fingerprint.isNotEmpty() -> fingerprint
                isReality || hasDomainSni -> "chrome"
                else -> ""
            }
            if (effectiveFp.isNotEmpty()) {
                put("utls", JSONObject().apply {
                    put("enabled", true)
                    put("fingerprint", effectiveFp)
                })
            }
            if (isReality && realityPublicKey.isNotBlank()) {
                // sing-box requires raw unpadded URL-safe Base64 for Reality public_key
                val cleanPbk = realityPublicKey.trim()
                    .replace('+', '-')
                    .replace('/', '_')
                    .trimEnd('=')
                val rawSid = realityShortId.trim().takeIf {
                    it.isNotEmpty() && it.length <= 16 && it.all { ch -> ch in '0'..'9' || ch in 'a'..'f' || ch in 'A'..'F' }
                }.orEmpty()
                // sing-box uses hex.DecodeString which rejects odd-length hex short_ids; pad cleanly to even length
                val cleanSid = if (rawSid.length % 2 == 1) "${rawSid}0" else rawSid
                put("reality", JSONObject().apply {
                    put("enabled", true)
                    put("public_key", cleanPbk)
                    if (cleanSid.isNotBlank()) {
                        put("short_id", cleanSid)
                    }
                })
            }
        }
    }

    private fun buildTransportObject(
        network: String,
        hostHeader: String,
        path: String,
        serviceName: String,
        headerType: String
    ): JSONObject? {
        return when (network) {
            "ws" -> {
                val (cleanPath, earlyData) = splitWebSocketEarlyData(path)
                JSONObject().apply {
                    put("type", "ws")
                    put("path", cleanPath)
                    if (hostHeader.isNotBlank()) {
                        put("headers", JSONObject().apply {
                            put("Host", hostHeader.trim())
                        })
                    }
                    if (earlyData != null && earlyData > 0) {
                        put("max_early_data", earlyData)
                        put("early_data_header_name", "Sec-WebSocket-Protocol")
                    }
                }
            }

            "grpc" -> JSONObject().apply {
                put("type", "grpc")
                val svc = serviceName.trim().removePrefix("/")
                if (svc.isNotEmpty()) {
                    put("service_name", svc)
                }
            }

            "http", "h2" -> JSONObject().apply {
                put("type", "http")
                if (hostHeader.isNotBlank()) {
                    val hosts = hostHeader.split(',').map { it.trim() }.filter { it.isNotEmpty() }
                    if (hosts.isNotEmpty()) {
                        put("host", JSONArray(hosts))
                    }
                }
                put("path", normalizePath(path))
            }

            "httpupgrade" -> JSONObject().apply {
                put("type", "httpupgrade")
                if (hostHeader.isNotBlank()) {
                    put("host", hostHeader.trim())
                }
                put("path", normalizePath(path))
            }

            "tcp", "raw", "" -> {
                if (headerType == "http") {
                    JSONObject().apply {
                        put("type", "http")
                        // Xray/V2Ray tcp headerType=http servers expect HTTP GET (sing-box defaults otherwise)
                        put("method", "GET")
                        if (hostHeader.isNotBlank()) {
                            val hosts = hostHeader.split(',').map { it.trim() }.filter { it.isNotEmpty() }
                            if (hosts.isNotEmpty()) {
                                put("host", JSONArray(hosts))
                            }
                        }
                        put("path", normalizePath(path))
                    }
                } else {
                    null
                }
            }

            else -> null
        }
    }

    private fun normalizeFingerprint(raw: String?): String {
        val cleaned = raw?.trim()?.lowercase().orEmpty()
        if (cleaned.isEmpty()) return ""
        if (cleaned == "none") return "none"
        if (cleaned == "random") return "randomized"
        return if (cleaned in VALID_UTLS_FINGERPRINTS) cleaned else "chrome"
    }

    private fun splitWebSocketEarlyData(rawPath: String): Pair<String, Int?> {
        val normalized = normalizePath(rawPath)
        val edMatch = Regex("""([?&])ed=(\d+)""").find(normalized) ?: return normalized to null
        val edValue = edMatch.groupValues[2].toIntOrNull()
        val prefix = normalized.substring(0, edMatch.range.first)
        val suffix = normalized.substring(edMatch.range.last + 1)
        val stripped = when {
            edMatch.groupValues[1] == "?" && suffix.startsWith("&") ->
                "$prefix?${suffix.removePrefix("&")}"
            else -> "$prefix$suffix"
        }.trimEnd('?', '&').ifBlank { "/" }
        return stripped to edValue
    }

    private fun normalizePath(rawPath: String): String {
        val trimmed = rawPath.trim()
        if (trimmed.isEmpty()) return "/"
        return if (trimmed.startsWith("/")) trimmed else "/$trimmed"
    }

    private fun parseQueryParams(rawUri: String): Map<String, String> {
        return runCatching {
            val beforeHash = rawUri.substringBefore('#')
            val queryIdx = beforeHash.indexOf('?')
            if (queryIdx < 0) return emptyMap()
            val query = beforeHash.substring(queryIdx + 1)
            val map = linkedMapOf<String, String>()
            for (pair in query.split('&')) {
                if (pair.isBlank()) continue
                val eq = pair.indexOf('=')
                if (eq > 0) {
                    val key = decodeUrl(pair.substring(0, eq)).trim().lowercase()
                    val value = decodeUrl(pair.substring(eq + 1)).trim()
                    if (key.isNotEmpty()) {
                        map[key] = value
                    }
                }
            }
            map
        }.getOrDefault(emptyMap())
    }

    private fun parseVmessJson(rawUri: String): JSONObject? {
        return runCatching {
            if (!rawUri.startsWith("vmess://", ignoreCase = true)) return null
            val payload = rawUri.substring("vmess://".length).substringBefore('#').trim()
            val json = decodeBase64Flexible(payload) ?: return null
            JSONObject(json)
        }.getOrNull()
    }

    private fun isInsecureParam(params: Map<String, String>): Boolean {
        val raw = params["allowinsecure"] ?: params["insecure"] ?: params["skip-cert-verify"] ?: return false
        return raw == "1" || raw.equals("true", ignoreCase = true)
    }

    private fun decodeUrl(value: String): String = runCatching {
        // Preserve literal '+' characters (common in Base64 Shadowsocks 2022 keys, Reality pbk, and WS paths)
        URLDecoder.decode(value.replace("+", "%2B"), Charsets.UTF_8.name())
    }.getOrDefault(value)

    private fun isIpAddress(host: String): Boolean {
        val ipv4 = Regex("""^\d{1,3}(\.\d{1,3}){3}$""")
        return ipv4.matches(host) || host.contains(':')
    }
}
