package com.example.domain.parser

import android.net.Uri
import android.util.Base64
import com.example.data.local.entity.V2RayConfigEntity
import com.example.data.model.V2RayProtocol
import com.example.domain.geo.ServerGeoResolver
import java.net.URLDecoder
import java.net.URLEncoder
import javax.inject.Inject
import javax.inject.Singleton
import org.json.JSONObject

data class ParseBatchResult(
    val parsed: List<V2RayConfigEntity>,
    val invalidCount: Int,
    val duplicateCount: Int = 0,
    val notices: List<String> = emptyList()
)

data class SmartInputAnalysis(
    val directConfigs: List<V2RayConfigEntity>,
    val subscriptionUrls: List<String>,
    val invalidCount: Int
)

@Singleton
class V2RayUriParser @Inject constructor() {

    companion object {
        private const val MAX_URI_LENGTH = 8192
        private const val MAX_BATCH_LINES = 4000
        private val INVISIBLE_CHARS_REGEX = Regex("""[\u200B-\u200F\u202A-\u202E\uFEFF]""")
        private val CONFIG_SCHEME_PREFIX_REGEX = Regex(
            pattern = """^(vless|vmess|trojan|ss|wireguard|wg)://""",
            option = RegexOption.IGNORE_CASE
        )
        private val CONFIG_SCHEME_REGEX = Regex(
            pattern = """(vless|vmess|trojan|ss|wireguard|wg)://[^\r\n<>'"`]+""",
            option = RegexOption.IGNORE_CASE
        )
        private val HTTP_URL_REGEX = Regex(
            pattern = """https?://[^\s<>'"`]+""",
            option = RegexOption.IGNORE_CASE
        )
    }

    /**
     * Intelligently inspects any pasted clipboard content (single link, bulk configs,
     * subscription URL(s) like Marzban/3x-ui/Hiddify, Telegram post with mixed text, or Base64 blob)
     * and separates direct V2Ray configs from HTTP/HTTPS subscription links automatically.
     */
    fun analyzeSmartInput(rawText: String, subscriptionId: Long? = null): SmartInputAnalysis {
        val cleaned = sanitizeInput(rawText)
        if (cleaned.isEmpty()) {
            return SmartInputAnalysis(emptyList(), emptyList(), 0)
        }

        val extractedConfigs = linkedSetOf<String>()
        val extractedSubUrls = linkedSetOf<String>()

        if (cleaned.startsWith("{") || cleaned.startsWith("[")) {
            val batch = parseBulkText(cleaned, subscriptionId)
            return SmartInputAnalysis(batch.parsed, emptyList(), batch.invalidCount)
        }

        // 1. Line-by-line scan first so remarks containing spaces/emojis after '#' stay intact
        for (rawLine in cleaned.lineSequence()) {
            val line = rawLine.trim()
            if (line.isEmpty()) continue
            when {
                CONFIG_SCHEME_PREFIX_REGEX.containsMatchIn(line) -> {
                    extractedConfigs.add(line.trimEnd(',', ';'))
                }

                line.startsWith("http://", ignoreCase = true) ||
                    line.startsWith("https://", ignoreCase = true) -> {
                    val url = line.substringBefore(' ').trimEnd(',', ';', ')', '.')
                    if (url.length <= MAX_URI_LENGTH) {
                        extractedSubUrls.add(url)
                    }
                }

                else -> {
                    // Mixed text (e.g., Telegram post containing links inside captions)
                    CONFIG_SCHEME_REGEX.findAll(line).forEach { match ->
                        extractedConfigs.add(match.value.trim().trimEnd(',', ';', ')'))
                    }
                    HTTP_URL_REGEX.findAll(line).forEach { match ->
                        val url = match.value.trimEnd(',', ';', ')', '.')
                        if (url.length <= MAX_URI_LENGTH) {
                            extractedSubUrls.add(url)
                        }
                    }
                }
            }
            if (extractedConfigs.size >= MAX_BATCH_LINES) break
        }

        // 2. If nothing matched directly, try Base64 decoding the payload
        if (extractedConfigs.isEmpty() && extractedSubUrls.isEmpty()) {
            val decoded = decodeBase64Flexible(cleaned)
            if (!decoded.isNullOrBlank()) {
                if (decoded.trimStart().firstOrNull() in listOf('{', '[')) {
                    val batch = parseBulkText(decoded, subscriptionId)
                    return SmartInputAnalysis(batch.parsed, emptyList(), batch.invalidCount)
                }
                for (rawLine in decoded.lineSequence()) {
                    val line = rawLine.trim()
                    if (line.isEmpty()) continue
                    if (CONFIG_SCHEME_PREFIX_REGEX.containsMatchIn(line)) {
                        extractedConfigs.add(line)
                    } else if (line.startsWith("http://", true) || line.startsWith("https://", true)) {
                        extractedSubUrls.add(line.substringBefore(' '))
                    }
                    if (extractedConfigs.size >= MAX_BATCH_LINES) break
                }
            }
        }

        val parsedConfigs = ArrayList<V2RayConfigEntity>(minOf(extractedConfigs.size, MAX_BATCH_LINES))
        var invalidCount = 0

        for (uri in extractedConfigs) {
            val entity = parseSingleUri(uri, subscriptionId)
            if (entity != null) {
                parsedConfigs.add(entity)
            } else {
                invalidCount++
            }
        }

        if (parsedConfigs.isEmpty() && extractedSubUrls.isEmpty()) {
            invalidCount = cleaned.lineSequence().count { it.isNotBlank() }.coerceAtLeast(1)
        }

        return SmartInputAnalysis(
            directConfigs = parsedConfigs,
            subscriptionUrls = extractedSubUrls.take(15),
            invalidCount = invalidCount
        )
    }

    fun parseBulkText(rawText: String, subscriptionId: Long? = null): ParseBatchResult {
        val cleaned = sanitizeInput(rawText)
        if (cleaned.isEmpty()) return ParseBatchResult(emptyList(), 0)

        val candidateLines = extractLines(cleaned)
        val limit = minOf(candidateLines.size, MAX_BATCH_LINES)
        val parsed = ArrayList<V2RayConfigEntity>(limit)
        val seenUris = HashSet<String>(limit)
        var invalidCount = 0
        val notices = candidateLines.take(3).takeWhile { panelNotice(it) != null }.mapNotNull(::panelNotice)

        for (i in notices.size until limit) {
            val line = candidateLines[i]
            if (!seenUris.add(line)) continue
            val entity = parseSingleUri(line, subscriptionId)
            if (entity != null) {
                parsed.add(entity)
            } else {
                invalidCount++
            }
        }
        return ParseBatchResult(parsed, invalidCount, limit - notices.size - seenUris.size, notices)
    }

    private fun panelNotice(line: String): String? {
        val uri = Uri.parse(line)
        if (!uri.host.orEmpty().endsWith(".invalid", ignoreCase = true)) return null
        return uri.fragment?.trim()?.takeIf(String::isNotEmpty)
    }

    private fun extractLines(text: String): List<String> {
        if (text.startsWith("{") || text.startsWith("[")) return xrayLinks(text)
        val direct = ArrayList<String>()
        for (rawLine in text.lineSequence()) {
            val line = rawLine.trim()
            if (line.isNotEmpty() && CONFIG_SCHEME_PREFIX_REGEX.containsMatchIn(line)) {
                direct.add(line)
                require(direct.size <= MAX_BATCH_LINES) { "Subscription exceeds entry limit" }
            }
        }
        if (direct.isNotEmpty()) return direct

        // Try Base64 decoding (standard V2Ray / Marzban / 3x-ui / Hiddify subscription format)
        val decoded = decodeBase64Flexible(text)
        if (!decoded.isNullOrBlank()) {
            if (decoded.trimStart().firstOrNull() in listOf('{', '[')) return xrayLinks(decoded)
            val decodedLines = ArrayList<String>()
            for (rawLine in decoded.lineSequence()) {
                val line = rawLine.trim()
                if (line.isNotEmpty() && CONFIG_SCHEME_PREFIX_REGEX.containsMatchIn(line)) {
                    decodedLines.add(line)
                    require(decodedLines.size <= MAX_BATCH_LINES) { "Subscription exceeds entry limit" }
                }
            }
            if (decodedLines.isNotEmpty()) return decodedLines
        }

        // Last resort regex extraction for inline/mixed blobs
        return CONFIG_SCHEME_REGEX.findAll(text)
            .take(MAX_BATCH_LINES)
            .map { it.value.trim().trimEnd(',', ';', ')') }
            .toList()
    }

    fun parseSingleUri(uriString: String, subscriptionId: Long? = null): V2RayConfigEntity? {
        val clean = sanitizeInput(uriString)
        if (clean.isEmpty() || clean.length > MAX_URI_LENGTH) return null

        return when {
            clean.substringBefore("://").lowercase() in setOf("wg", "wireguard") ->
                runCatching {
                    val wg = WireGuardLink.parse(clean)
                    val remark = wg.name.ifBlank { "${wg.host}:${wg.port}" }
                    val geo = ServerGeoResolver.inferInitialGeo(remark = remark, host = wg.host, sni = "")
                    V2RayConfigEntity(remark = remark.take(80), protocol = V2RayProtocol.WIREGUARD.name,
                        host = wg.host, port = wg.port, network = "udp", security = "wireguard",
                        credential = wg.privateKey, rawUri = clean, subscriptionId = subscriptionId,
                        countryCode = geo.countryCode, isTunnel = geo.isTunnel)
                }.getOrNull()

            clean.startsWith("vless://", ignoreCase = true) ->
                parseVlessOrTrojan(clean, V2RayProtocol.VLESS, subscriptionId)

            clean.startsWith("trojan://", ignoreCase = true) ->
                parseVlessOrTrojan(clean, V2RayProtocol.TROJAN, subscriptionId)

            clean.startsWith("vmess://", ignoreCase = true) ->
                parseVmess(clean, subscriptionId)

            clean.startsWith("ss://", ignoreCase = true) ->
                parseShadowsocks(clean, subscriptionId)

            else -> null
        }
    }

    private fun parseVlessOrTrojan(
        raw: String,
        protocol: V2RayProtocol,
        subscriptionId: Long?
    ): V2RayConfigEntity? {
        return runCatching {
            val hashIdx = raw.indexOf('#')
            val beforeHash = if (hashIdx >= 0) raw.substring(0, hashIdx) else raw
            val rawFragment = if (hashIdx >= 0) raw.substring(hashIdx + 1) else ""

            val uri = Uri.parse(beforeHash)
            val host = uri.host?.trim()?.removeSurrounding("[", "]").orEmpty()
            val security = uri.getQueryParameter("security")?.lowercase()?.takeIf { it.isNotBlank() }
                ?: if (protocol == V2RayProtocol.TROJAN) "tls" else "none"
            val rawPort = uri.port
            val port = if (rawPort in 1..65535) {
                rawPort
            } else if (security == "tls" || security == "reality" || protocol == V2RayProtocol.TROJAN) {
                443
            } else {
                80
            }
            if (!isValidHost(host) || port !in 1..65535) return null

            val credential = uri.userInfo.orEmpty()
            val network = uri.getQueryParameter("type")?.lowercase()?.takeIf { it.isNotBlank() } ?: "tcp"
            val sni = uri.getQueryParameter("sni")
                ?: uri.getQueryParameter("host")
                ?: ""
            val path = uri.getQueryParameter("path")
                ?: uri.getQueryParameter("serviceName")
                ?: ""
            val remark = decodeUrlComponent(rawFragment).trim().ifBlank { "$host:$port" }
            val geo = ServerGeoResolver.inferInitialGeo(remark = remark, host = host, sni = sni)

            V2RayConfigEntity(
                remark = remark.take(80),
                protocol = protocol.name,
                host = host,
                port = port,
                network = network.take(24),
                security = security.take(24),
                sni = sni.take(128),
                path = path.take(128),
                credential = credential.take(256),
                rawUri = raw,
                subscriptionId = subscriptionId,
                countryCode = geo.countryCode,
                isTunnel = geo.isTunnel
            )
        }.getOrNull()
    }

    private fun parseVmess(raw: String, subscriptionId: Long?): V2RayConfigEntity? {
        return runCatching {
            val afterScheme = raw.substring("vmess://".length).trim()
            val hashIdx = afterScheme.indexOf('#')
            val payload = if (hashIdx >= 0) afterScheme.substring(0, hashIdx).trim() else afterScheme
            val fallbackRemark = if (hashIdx >= 0) decodeUrlComponent(afterScheme.substring(hashIdx + 1)).trim() else ""

            // Support modern URL-style vmess://uuid@host:port?... in addition to classic Base64 JSON
            if (payload.contains('@') && !payload.startsWith("eyJ")) {
                return parseVlessOrTrojan(raw, V2RayProtocol.VMESS, subscriptionId)
            }

            val jsonText = decodeBase64Flexible(payload) ?: return null
            val obj = JSONObject(jsonText)

            val host = obj.optString("add").trim()
            val port = obj.optString("port").toIntOrNull() ?: obj.optInt("port", -1)
            if (!isValidHost(host) || port !in 1..65535) return null

            val remark = obj.optString("ps").trim()
                .ifBlank { fallbackRemark }
                .ifBlank { "$host:$port" }
            val network = obj.optString("net").trim().lowercase().ifBlank { "tcp" }
            val tls = obj.optString("tls").trim().lowercase().ifBlank { "none" }
            val sni = obj.optString("sni").ifBlank { obj.optString("host") }.trim()
            val path = obj.optString("path").trim()
            val uuid = obj.optString("id").trim()
            val geo = ServerGeoResolver.inferInitialGeo(remark = remark, host = host, sni = sni)

            V2RayConfigEntity(
                remark = remark.take(80),
                protocol = V2RayProtocol.VMESS.name,
                host = host,
                port = port,
                network = network.take(24),
                security = tls.take(24),
                sni = sni.take(128),
                path = path.take(128),
                credential = uuid.take(128),
                rawUri = raw,
                subscriptionId = subscriptionId,
                countryCode = geo.countryCode,
                isTunnel = geo.isTunnel
            )
        }.getOrNull()
    }

    private fun parseShadowsocks(raw: String, subscriptionId: Long?): V2RayConfigEntity? {
        return runCatching {
            val withoutScheme = raw.substring("ss://".length)
            val hashIdx = withoutScheme.indexOf('#')
            val mainPart = if (hashIdx >= 0) withoutScheme.substring(0, hashIdx) else withoutScheme
            val fragment = if (hashIdx >= 0) decodeUrlComponent(withoutScheme.substring(hashIdx + 1)).trim() else ""

            val queryIdx = mainPart.indexOf('?')
            val body = if (queryIdx >= 0) mainPart.substring(0, queryIdx) else mainPart

            val (userInfo, hostPort) = if (body.contains('@')) {
                val atIdx = body.lastIndexOf('@')
                val encodedCred = Uri.decode(body.substring(0, atIdx))
                val decodedCred = if (encodedCred.contains(':')) {
                    encodedCred
                } else {
                    decodeBase64Flexible(encodedCred) ?: encodedCred
                }
                decodedCred to body.substring(atIdx + 1)
            } else {
                val decoded = decodeBase64Flexible(body) ?: return null
                val atIdx = decoded.lastIndexOf('@')
                if (atIdx < 0) return null
                decoded.substring(0, atIdx) to decoded.substring(atIdx + 1)
            }

            val (host, port) = splitHostPort(hostPort.removeSuffix("/")) ?: return null
            if (!isValidHost(host) || port !in 1..65535) return null

            val remark = fragment.ifBlank { "$host:$port" }
            val geo = ServerGeoResolver.inferInitialGeo(remark = remark, host = host)

            V2RayConfigEntity(
                remark = remark.take(80),
                protocol = V2RayProtocol.SHADOWSOCKS.name,
                host = host,
                port = port,
                network = "tcp",
                security = "aead",
                sni = "",
                path = "",
                credential = userInfo.take(256),
                rawUri = raw,
                subscriptionId = subscriptionId,
                countryCode = geo.countryCode,
                isTunnel = geo.isTunnel
            )
        }.getOrNull()
    }

    fun buildManualConfig(
        existingId: Long = 0L,
        remark: String,
        protocol: V2RayProtocol,
        host: String,
        port: Int,
        credential: String,
        network: String,
        security: String,
        sni: String,
        path: String
    ): V2RayConfigEntity? {
        val cleanHost = host.trim()
        if (!isValidHost(cleanHost) || port !in 1..65535) return null

        val cleanRemark = remark.trim().ifBlank { "$cleanHost:$port" }.take(80)
        val cleanCred = credential.trim().ifBlank { "00000000-0000-0000-0000-000000000000" }
        val cleanNet = network.trim().lowercase().ifBlank { "tcp" }
        val cleanSec = security.trim().lowercase().ifBlank { "tls" }
        val cleanSni = sni.trim()
        val cleanPath = path.trim()

        val encodedRemark = URLEncoder.encode(cleanRemark, Charsets.UTF_8.name())
        val rawUri = when (protocol) {
            V2RayProtocol.WIREGUARD -> return null
            V2RayProtocol.VLESS, V2RayProtocol.TROJAN -> {
                val scheme = protocol.scheme
                val params = buildList {
                    add("type=$cleanNet")
                    add("security=$cleanSec")
                    if (cleanSni.isNotEmpty()) add("sni=${URLEncoder.encode(cleanSni, Charsets.UTF_8.name())}")
                    if (cleanPath.isNotEmpty()) add("path=${URLEncoder.encode(cleanPath, Charsets.UTF_8.name())}")
                }.joinToString("&")
                "$scheme$cleanCred@$cleanHost:$port?$params#$encodedRemark"
            }

            V2RayProtocol.VMESS -> {
                val json = JSONObject().apply {
                    put("v", "2")
                    put("ps", cleanRemark)
                    put("add", cleanHost)
                    put("port", port.toString())
                    put("id", cleanCred)
                    put("aid", "0")
                    put("net", cleanNet)
                    put("type", "none")
                    put("host", cleanSni)
                    put("path", cleanPath)
                    put("tls", if (cleanSec == "none") "" else cleanSec)
                    put("sni", cleanSni)
                }.toString()
                val encoded = Base64.encodeToString(json.toByteArray(Charsets.UTF_8), Base64.NO_WRAP)
                "vmess://$encoded"
            }

            V2RayProtocol.SHADOWSOCKS -> {
                val credPair = if (cleanCred.contains(':')) cleanCred else "chacha20-ietf-poly1305:$cleanCred"
                val encoded = Base64.encodeToString(
                    credPair.toByteArray(Charsets.UTF_8),
                    Base64.NO_WRAP or Base64.URL_SAFE
                )
                "ss://$encoded@$cleanHost:$port#$encodedRemark"
            }
        }

        val geo = ServerGeoResolver.inferInitialGeo(remark = cleanRemark, host = cleanHost, sni = cleanSni)
        return V2RayConfigEntity(
            id = existingId,
            remark = cleanRemark,
            protocol = protocol.name,
            host = cleanHost,
            port = port,
            network = cleanNet,
            security = cleanSec,
            sni = cleanSni,
            path = cleanPath,
            credential = cleanCred,
            rawUri = rawUri,
            countryCode = geo.countryCode,
            isTunnel = geo.isTunnel
        )
    }

    fun inferSubscriptionNameFromUrl(rawUrl: String): String {
        return runCatching {
            val uri = Uri.parse(rawUrl)
            val host = uri.host?.removePrefix("www.")?.take(36).orEmpty()
            val lastSeg = uri.lastPathSegment?.take(14).orEmpty()
            when {
                host.isNotBlank() && lastSeg.isNotBlank() -> "$host • $lastSeg"
                host.isNotBlank() -> host
                else -> "Subscription"
            }
        }.getOrDefault("Subscription")
    }

    fun decodeHeaderTitle(rawHeader: String?): String? {
        if (rawHeader.isNullOrBlank()) return null
        val trimmed = rawHeader.trim()
        if (trimmed.equals("inline", ignoreCase = true) ||
            trimmed.equals("attachment", ignoreCase = true)
        ) {
            return null
        }
        // Extract filename*=UTF-8''... or filename="..." from Content-Disposition headers
        if (trimmed.contains("filename", ignoreCase = true)) {
            val utf8Match = Regex("""filename\*=(?:UTF-8''|utf-8'')([^;\r\n]+)""").find(trimmed)
            if (utf8Match != null) {
                return decodeUrlComponent(utf8Match.groupValues[1].trim().trim('"'))
                    .trim()
                    .take(60)
                    .takeIf { it.isNotBlank() }
            }
            val plainMatch = Regex("""filename="?([^";\r\n]+)"?""", RegexOption.IGNORE_CASE).find(trimmed)
            if (plainMatch != null) {
                return decodeUrlComponent(plainMatch.groupValues[1].trim())
                    .trim()
                    .take(60)
                    .takeIf { it.isNotBlank() }
            }
            return null
        }
        return if (trimmed.startsWith("base64:", ignoreCase = true)) {
            decodeBase64Flexible(trimmed.substring("base64:".length))?.trim()?.take(60)
        } else {
            decodeUrlComponent(trimmed).trim().take(60)
        }?.takeIf { it.isNotBlank() }
    }

    private fun sanitizeInput(input: String): String {
        return INVISIBLE_CHARS_REGEX.replace(input, "").trim()
    }

    private fun splitHostPort(hostPort: String): Pair<String, Int>? {
        val trimmed = hostPort.trim()
        return if (trimmed.startsWith("[")) {
            val endBracket = trimmed.indexOf(']')
            if (endBracket < 0) return null
            val host = trimmed.substring(1, endBracket)
            val portStr = trimmed.substring(endBracket + 1).removePrefix(":")
            val port = portStr.toIntOrNull() ?: return null
            host to port
        } else {
            val colonIdx = trimmed.lastIndexOf(':')
            if (colonIdx <= 0) return null
            val host = trimmed.substring(0, colonIdx)
            val port = trimmed.substring(colonIdx + 1).toIntOrNull() ?: return null
            host to port
        }
    }

    private fun isValidHost(host: String): Boolean {
        if (host.isBlank() || host.length > 253) return false
        if (host.any { it.isWhitespace() || it.code < 32 }) return false
        val lower = host.lowercase()
        // Reject panel dummy info/notice banners (e.g. Astra/Config Plus notice.invalid, 0.0.0.0, localhost)
        if (lower == "localhost" ||
            lower == "0.0.0.0" ||
            lower == "127.0.0.1" ||
            lower == "::1" ||
            lower.endsWith(".invalid") ||
            lower.endsWith(".local.invalid")
        ) {
            return false
        }
        return true
    }

    private fun decodeUrlComponent(value: String): String {
        if (value.isBlank()) return ""
        return runCatching {
            URLDecoder.decode(value, Charsets.UTF_8.name())
        }.getOrDefault(value)
    }

}
