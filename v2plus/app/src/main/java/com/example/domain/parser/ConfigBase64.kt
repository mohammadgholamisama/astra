package com.example.domain.parser

import android.util.Base64

internal fun decodeBase64Flexible(input: String): String? {
    val cleaned = input.filterNot(Char::isWhitespace)
    if (cleaned.isEmpty()) return null
    val padded = when (cleaned.length % 4) {
        2 -> "$cleaned=="
        3 -> "$cleaned="
        else -> cleaned
    }

    // Android's standard decoder can skip URL-safe characters and return corrupted bytes.
    val flags = if ('-' in cleaned || '_' in cleaned) Base64.URL_SAFE else Base64.DEFAULT
    return runCatching { Base64.decode(padded, flags).toString(Charsets.UTF_8) }
        .getOrNull()?.takeIf { decoded -> decoded.any { !it.isISOControl() } }
}
