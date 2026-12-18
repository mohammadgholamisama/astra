package com.example.domain.parser

import java.text.Normalizer

private val delimiters = Regex("[^\\p{L}\\p{N}]+")
private val trafficAmount = Regex("""[\p{Nd}]+(?:[.,٫][\p{Nd}]+)?\s*(?:[kmgt]i?b?|گیگ(?:ابایت)?|مگ(?:ابایت)?|ترابایت)(?![\p{L}])""")
private val duration = Regex("""[\p{Nd}]+\s*(?:d(?:ays?)?|h(?:ours?)?|روز|ساعت|ماه)(?![\p{L}])""")

private fun normalizeNotice(text: String): String =
    Normalizer.normalize(text, Normalizer.Form.NFKC)
        .lowercase()
        .replace('ي', 'ی')
        .replace('ك', 'ک')

private fun isRefreshNotice(compact: String): Boolean =
    ("آپدیت" in compact || "اپدیت" in compact || "بروزرسانی" in compact ||
        "بهروزرسانی" in compact) &&
        ("قبل" in compact || "آخرینبار" in compact || "آخرینبهروزرسانی" in compact) ||
        "lastupdated" in compact

private fun isQuotaWarning(compact: String): Boolean =
    listOf("اتمامحجم", "تمامشده", "منقضی", "غیرفعال", "expired", "quotaexceeded")
        .any(compact::contains)

fun subscriptionNoticesForDisplay(notices: List<String>): List<String> {
    val cleaned = notices.map(String::trim).filter(String::isNotEmpty)
    val normalized = cleaned.map(::normalizeNotice)
    val compact = normalized.map { it.replace(delimiters, "") }
    // Older Astra feeds send status, branding and refresh instructions as three
    // untyped banners. Use the refresh instructions as the anchor for that layout.
    val hasLegacyHeader = cleaned.size == 3 && isRefreshNotice(compact[2]) &&
        compact.take(2).none { isRefreshNotice(it) || isQuotaWarning(it) }
    return cleaned.filterIndexed { index, _ ->
        val text = compact[index]
        when {
            isRefreshNotice(text) || isQuotaWarning(text) -> true
            hasLegacyHeader && index < 2 -> false
            "کانفیگپلاس" in text || "configplus" in text || "همیشهوصلباش" in text -> false
            trafficAmount.containsMatchIn(normalized[index]) &&
                duration.containsMatchIn(normalized[index]) -> false
            else -> true
        }
    }.distinct()
}
