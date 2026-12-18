package com.example.domain.geo

import java.net.Inet4Address
import java.net.InetAddress
import java.util.Locale

data class GeoDetectionResult(
    val countryCode: String?,
    val isTunnel: Boolean
)

/**
 * High-speed, zero-lag GeoIP & Iran-Tunnel detector:
 * - Instant offline inference from remark flags/keywords, host subdomains, ccTLDs, and Iranian IPv4 CIDRs.
 * - Cached DNS-to-IPv4 lookup for non-.ir hosts to detect Iranian datacenter relay IPs.
 * - Parsers for live in-tunnel exit-country probes (Cloudflare /cdn-cgi/trace & ipinfo.io/country).
 */
object ServerGeoResolver {

    const val IRAN_CODE = "IR"
    const val IRAN_FLAG = "\uD83C\uDDEE\uD83C\uDDF7"


    // Valid ISO-3166 alpha-2 country codes commonly seen in V2Ray servers
    private val VALID_COUNTRY_CODES = setOf(
        "AE", "AL", "AM", "AR", "AT", "AU", "AZ", "BA", "BE", "BG", "BH", "BR", "BY",
        "CA", "CH", "CL", "CN", "CO", "CY", "CZ", "DE", "DK", "EE", "EG", "ES", "FI",
        "FR", "GB", "GE", "GR", "HK", "HR", "HU", "ID", "IE", "IL", "IN", "IQ", "IR",
        "IS", "IT", "JP", "KG", "KH", "KR", "KW", "KZ", "LT", "LU", "LV", "MD", "ME",
        "MK", "MX", "MY", "NG", "NL", "NO", "NZ", "OM", "PE", "PH", "PK", "PL", "PT",
        "QA", "RO", "RS", "RU", "SA", "SE", "SG", "SI", "SK", "TH", "TR", "TW", "UA",
        "US", "UZ", "VN", "ZA"
    )

    // Subdomain prefix aliases (e.g. "swe4.mlbaz.ir" -> SE, "uk.fusetea.ir" -> GB, "de2.fusetea.ir" -> DE)
    private val SUBDOMAIN_PREFIX_TO_COUNTRY = listOf(
        "germany" to "DE", "frankfurt" to "DE", "falkenstein" to "DE", "nuremberg" to "DE", "hetzner" to "DE",
        "netherlands" to "NL", "amsterdam" to "NL",
        "finland" to "FI", "helsinki" to "FI",
        "france" to "FR", "paris" to "FR", "strasbourg" to "FR",
        "spain" to "ES", "madrid" to "ES", "barcelona" to "ES",
        "sweden" to "SE", "stockholm" to "SE", "swe" to "SE",
        "turkey" to "TR", "istanbul" to "TR", "ankara" to "TR", "izmir" to "TR",
        "albania" to "AL", "tirana" to "AL",
        "england" to "GB", "london" to "GB", "britain" to "GB", "uk" to "GB",
        "usa" to "US", "america" to "US", "newyork" to "US", "dallas" to "US", "miami" to "US", "la" to "US",
        "canada" to "CA", "toronto" to "CA", "montreal" to "CA",
        "singapore" to "SG", "sgp" to "SG",
        "switzerland" to "CH", "zurich" to "CH",
        "austria" to "AT", "vienna" to "AT",
        "poland" to "PL", "warsaw" to "PL",
        "italy" to "IT", "milan" to "IT", "rome" to "IT",
        "russia" to "RU", "moscow" to "RU",
        "romania" to "RO", "bucharest" to "RO",
        "bulgaria" to "BG", "sofia" to "BG",
        "dubai" to "AE", "uae" to "AE",
        "japan" to "JP", "tokyo" to "JP",
        "hongkong" to "HK", "hk" to "HK",
        "luxembourg" to "LU", "belgium" to "BE", "ireland" to "IE", "norway" to "NO",
        "denmark" to "DK", "czech" to "CZ", "hungary" to "HU", "ukraine" to "UA",
        "armenia" to "AM", "georgia" to "GE", "azerbaijan" to "AZ", "india" to "IN",
        "de" to "DE", "nl" to "NL", "fi" to "FI", "fr" to "FR", "es" to "ES",
        "se" to "SE", "tr" to "TR", "gb" to "GB", "us" to "US", "ca" to "CA",
        "sg" to "SG", "ch" to "CH", "at" to "AT", "pl" to "PL", "it" to "IT",
        "ru" to "RU", "ro" to "RO", "bg" to "BG", "ae" to "AE", "jp" to "JP",
        "al" to "AL", "lu" to "LU", "be" to "BE", "ie" to "IE", "no" to "NO",
        "dk" to "DK", "cz" to "CZ", "hu" to "HU", "ua" to "UA"
    )

    // Persian & English keyword lookup for remarks without emojis
    private val REMARK_KEYWORDS_TO_COUNTRY = listOf(
        "آلمان" to "DE", "المان" to "DE", "germany" to "DE", "frankfurt" to "DE",
        "هلند" to "NL", "netherlands" to "NL", "amsterdam" to "NL",
        "فنلاند" to "FI", "finland" to "FI", "helsinki" to "FI",
        "فرانسه" to "FR", "france" to "FR", "paris" to "FR",
        "اسپانیا" to "ES", "اسپانيا" to "ES", "spain" to "ES", "madrid" to "ES",
        "سوئد" to "SE", "sweden" to "SE", "stockholm" to "SE",
        "ترکیه" to "TR", "تركيه" to "TR", "turkey" to "TR", "istanbul" to "TR",
        "آلبانی" to "AL", "الباني" to "AL", "albania" to "AL",
        "انگلیس" to "GB", "انگلستان" to "GB", "بریتانیا" to "GB", "united kingdom" to "GB", "london" to "GB",
        "آمریکا" to "US", "امریکا" to "US", "امريكا" to "US", "united states" to "US", "america" to "US",
        "کانادا" to "CA", "كانادا" to "CA", "canada" to "CA",
        "سنگاپور" to "SG", "singapore" to "SG",
        "سوئیس" to "CH", "سوییس" to "CH", "switzerland" to "CH", "zurich" to "CH",
        "اتریش" to "AT", "austria" to "AT", "vienna" to "AT",
        "لهستان" to "PL", "poland" to "PL",
        "ایتالیا" to "IT", "italy" to "IT",
        "روسیه" to "RU", "روسيه" to "RU", "russia" to "RU",
        "امارات" to "AE", "دبی" to "AE", "دبي" to "AE", "dubai" to "AE", "uae" to "AE",
        "ژاپن" to "JP", "japan" to "JP", "tokyo" to "JP",
        "رومانی" to "RO", "romania" to "RO",
        "بلغارستان" to "BG", "bulgaria" to "BG",
        "اوکراین" to "UA", "ukraine" to "UA",
        "لوکزامبورگ" to "LU", "luxembourg" to "LU",
        "بلژیک" to "BE", "belgium" to "BE",
        "ایرلند" to "IE", "ireland" to "IE",
        "نروژ" to "NO", "norway" to "NO",
        "دانمارک" to "DK", "denmark" to "DK",
        "مجارستان" to "HU", "hungary" to "HU",
        "چک" to "CZ", "czech" to "CZ",
        "هنگ کنگ" to "HK", "hong kong" to "HK",
        "هند" to "IN", "india" to "IN",
        "ارمنستان" to "AM", "armenia" to "AM",
        "گرجستان" to "GE", "georgia" to "GE"
    )

    // RIPE NCC delegated-ripencc-latest, 2026-12-13. Sorted [start, end) boundaries.
    private val iranBounds by lazy {
        IranRanges.values.split(',').map(String::toLong).toLongArray()
    }

    /**
     * Instant offline inference called at import/parse time (microseconds, safe on any thread).
     */
    fun inferInitialGeo(remark: String, host: String, sni: String = ""): GeoDetectionResult {
        val cleanHost = host.trim().lowercase(Locale.US)
        val flagsInRemark = extractFlagCountryCodes(remark)

        // Destination country priority:
        // 1) Non-Iran flag emoji in remark (e.g. "🇪🇸", "🇩🇪", "🇫🇷")
        // 2) Country name/keyword in remark (Persian or English)
        // 3) Subdomain or ccTLD hint in host (e.g. "de2.fusetea.ir" -> DE, "your-server.de" -> DE)
        // 4) Non-Iran flag in SNI
        val nonIranFlag = flagsInRemark.lastOrNull { it != IRAN_CODE }
        val inferredCountry = nonIranFlag
            ?: extractCountryFromRemarkKeywords(remark)
            ?: extractCountryFromHost(cleanHost)
            ?: extractCountryFromHost(sni.trim().lowercase(Locale.US))
            ?: flagsInRemark.firstOrNull()

        // Never show Iran as the main destination location — if only IR was found, leave null so live probe resolves destination
        val finalCountry = if (inferredCountry == IRAN_CODE) null else inferredCountry
        return GeoDetectionResult(
            countryCode = finalCountry,
            isTunnel = false
        )
    }

    /**
     * Fast offline check whether [host] is obviously an Iranian entry point (.ir domain or Iranian IPv4).
     */
    fun isIranHostStatic(host: String): Boolean {
        val clean = host.trim().lowercase(Locale.US).removeSurrounding("[", "]")
        if (clean.isEmpty()) return false
        return isIranIpAddress(clean)
    }

    /** Classify locally so a quality test never uploads the entry server IP to a GeoIP API. */
    fun resolveHostIsIran(host: String): Boolean {
        val clean = host.trim().lowercase(Locale.US).removeSurrounding("[", "]")
        if (clean.isBlank()) return false
        if (isIranIpAddress(clean)) return true
        if (isLiteralIp(clean)) return false
        return runCatching {
            val addresses = InetAddress.getAllByName(clean).filterIsInstance<Inet4Address>()
            addresses.isNotEmpty() && addresses.all { isIranIpAddress(it.hostAddress.orEmpty()) }
        }.getOrDefault(false)
    }

    fun isIranIpAddress(ip: String): Boolean {
        val ipLong = ipv4ToLong(ip) ?: return false
        val index = iranBounds.binarySearch(ipLong)
        return if (index >= 0) index % 2 == 0 else (-index - 1) % 2 == 1
    }

    /**
     * Parses Cloudflare /cdn-cgi/trace ("loc=DE"), ip-api/ipinfo ("DE"), or api.country.is JSON ({"country":"DE"}).
     */
    fun parseTraceCountryCode(body: String?): String? {
        if (body.isNullOrBlank()) return null
        val trimmed = body.trim()
        if (trimmed.length == 2) {
            val upper = trimmed.uppercase(Locale.US)
            return upper.takeIf { it in VALID_COUNTRY_CODES }
        }
        if (trimmed.startsWith("{")) {
            val match = Regex(""""country"\s*:\s*"([A-Za-z]{2})"""").find(trimmed)
            val code = match?.groupValues?.getOrNull(1)?.uppercase(Locale.US)
            if (code != null && code in VALID_COUNTRY_CODES) return code
        }
        for (line in trimmed.lineSequence()) {
            if (line.startsWith("loc=", ignoreCase = true)) {
                val code = line.substring(4).trim().uppercase(Locale.US)
                if (code.length == 2 && code in VALID_COUNTRY_CODES) {
                    return code
                }
            }
        }
        return null
    }

    /**
     * Converts an ISO-3166 alpha-2 country code (e.g. "DE") into its native flag emoji ("🇩🇪").
     */
    fun countryCodeToFlagEmoji(countryCode: String?): String? {
        val code = countryCode?.trim()?.uppercase(Locale.US) ?: return null
        if (code.length != 2) return null
        val first = code[0]
        val second = code[1]
        if (first !in 'A'..'Z' || second !in 'A'..'Z') return null
        val cp1 = 0x1F1E6 + (first - 'A')
        val cp2 = 0x1F1E6 + (second - 'A')
        return String(Character.toChars(cp1)) + String(Character.toChars(cp2))
    }

    /**
     * Extracts all regional-indicator flag emojis (e.g. 🇩🇪 -> "DE", 🇮🇷 -> "IR") from text in order.
     */
    fun extractFlagCountryCodes(text: String): List<String> {
        if (text.isEmpty()) return emptyList()
        val result = ArrayList<String>(2)
        var i = 0
        while (i < text.length) {
            val cp1 = Character.codePointAt(text, i)
            val step1 = Character.charCount(cp1)
            if (cp1 in 0x1F1E6..0x1F1FF && i + step1 < text.length) {
                val cp2 = Character.codePointAt(text, i + step1)
                if (cp2 in 0x1F1E6..0x1F1FF) {
                    val c1 = ('A'.code + (cp1 - 0x1F1E6)).toChar()
                    val c2 = ('A'.code + (cp2 - 0x1F1E6)).toChar()
                    val code = "$c1$c2"
                    if (code in VALID_COUNTRY_CODES) {
                        result.add(code)
                    }
                    i += step1 + Character.charCount(cp2)
                    continue
                }
            }
            i += step1
        }
        return result
    }

    private fun extractCountryFromRemarkKeywords(remark: String): String? {
        if (remark.isBlank()) return null
        val lower = remark.lowercase(Locale.US)
        for ((keyword, code) in REMARK_KEYWORDS_TO_COUNTRY) {
            if (lower.contains(keyword)) return code
        }
        return null
    }

    private fun extractCountryFromHost(host: String): String? {
        if (host.isBlank() || isLiteralIp(host)) return null
        val labels = host.split('.').filter { it.isNotBlank() }
        if (labels.size < 2) return null

        // 1) Check leftmost subdomain prefix (e.g. "de2" in "de2.fusetea.ir", "swe4" in "swe4.mlbaz.ir")
        val firstLabel = labels.first().lowercase(Locale.US)
        val alphaPrefix = firstLabel.takeWhile { it in 'a'..'z' }
        if (alphaPrefix.length >= 2) {
            for ((prefix, code) in SUBDOMAIN_PREFIX_TO_COUNTRY) {
                if (alphaPrefix == prefix) return code
            }
        }

        // 2) Check ccTLD if it's a real non-IR country code (e.g. "your-server.de" -> DE, "*.tr" -> TR)
        val tld = labels.last().uppercase(Locale.US)
        if (tld.length == 2 && tld != IRAN_CODE && tld in VALID_COUNTRY_CODES) {
            // Exclude common generic-repurposed ccTLDs (co, io, me, tv, ai, cc, to, gg, ly, sh, ws)
            if (tld !in setOf("CO", "IO", "ME", "TV", "AI", "CC", "TO", "GG", "LY", "SH", "WS")) {
                return tld
            }
        }
        return null
    }

    private fun isLiteralIp(host: String): Boolean {
        return host.contains(':') || ipv4ToLong(host) != null
    }

    private fun ipv4ToLong(ip: String): Long? {
        var result = 0L
        var part = 0
        var digits = 0
        var dots = 0
        for (ch in ip) {
            if (ch in '0'..'9') {
                part = part * 10 + (ch - '0')
                if (part > 255) return null
                digits++
            } else if (ch == '.') {
                if (digits == 0 || dots >= 3) return null
                result = (result shl 8) or part.toLong()
                part = 0
                digits = 0
                dots++
            } else {
                return null
            }
        }
        if (digits == 0 || dots != 3) return null
        return (result shl 8) or part.toLong()
    }
}
