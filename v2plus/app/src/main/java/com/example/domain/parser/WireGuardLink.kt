package com.example.domain.parser

import android.net.Uri
import android.util.Base64

internal class WireGuardLink private constructor(raw: String) {
    private val body = raw.substringAfter("://").substringBefore('#')
    private val params = body.substringAfter('?', "").split('&').associate {
        Uri.decode(it.substringBefore('=')).lowercase() to Uri.decode(it.substringAfter('=', ""))
    }
    private fun key(value: String): String {
        val bytes = Base64.decode(value.replace('-', '+').replace('_', '/'), Base64.DEFAULT)
        require(bytes.size == 32)
        return Base64.encodeToString(bytes, Base64.NO_WRAP)
    }
    private fun list(value: String) = value.split(',').map(String::trim).filter(String::isNotBlank)

    val name = Uri.decode(raw.substringAfter('#', ""))
    val privateKey = key(Uri.decode(body.substringBefore('@')))
    val endpoint = body.substringAfter('@').substringBefore('?').trimEnd('/')
    val host = endpoint.substringBeforeLast(':').removeSurrounding("[", "]")
    val port = endpoint.substringAfterLast(':').toInt()
    val publicKey = key(params.getValue("publickey"))
    val psk = params["presharedkey"]?.takeIf(String::isNotBlank)?.let(::key)
    val addresses = list(params.getValue("address")).map {
        if ('/' in it) it else it + if (':' in it) "/128" else "/32"
    }
    val allowed = list(params["allowedips"].orEmpty()).ifEmpty { listOf("0.0.0.0/0", "::/0") }
    val mtu = params["mtu"]?.toIntOrNull()?.takeIf { it in 576..9000 } ?: 1420
    val keepAlive = params["keepalive"]?.toIntOrNull()?.takeIf { it in 0..65535 } ?: 25
    val reserved = params["reserved"]?.takeIf(String::isNotBlank)?.let { value ->
        list(value).map { it.toInt().also { byte -> require(byte in 0..255) } }.also { require(it.size == 3) }
    }
    init {
        require('@' in body && host.isNotBlank() && port in 1..65535 && addresses.isNotEmpty())
    }
    companion object {
        fun parse(raw: String) = WireGuardLink(raw)
    }
}
