package com.example.data.model

enum class V2RayProtocol(val displayName: String, val scheme: String) {
    VLESS("VLESS", "vless://"),
    VMESS("VMess", "vmess://"),
    TROJAN("Trojan", "trojan://"),
    WIREGUARD("WireGuard", "wireguard://"),
    SHADOWSOCKS("SS", "ss://");

    companion object {
        fun fromString(value: String): V2RayProtocol {
            return entries.firstOrNull { it.name.equals(value, ignoreCase = true) } ?: VLESS
        }
    }
}

enum class TargetService {
    GENERAL,
    INSTAGRAM,
    TELEGRAM,
    YOUTUBE,
    GAMING
}

enum class AppLanguage {
    FA,
    EN,
    AR_IQ,
    RU,
    ZH;

    val isRtl: Boolean
        get() = this == FA || this == AR_IQ
}

enum class AppThemeMode {
    SYSTEM,
    DARK,
    LIGHT
}

enum class ConnectionMode {
    TUN_AND_PROXY,
    PROXY_ONLY
}

data class UserPreferences(
    val language: AppLanguage = AppLanguage.FA,
    val themeMode: AppThemeMode = AppThemeMode.SYSTEM,
    val autoPingOnImport: Boolean = false,
    val autoSortByPing: Boolean = true,
    val autoConnectEnabled: Boolean = false,
    val connectionMode: ConnectionMode = ConnectionMode.TUN_AND_PROXY,
    val excludedAppPackages: Set<String> = emptySet(),
    val pingTimeoutMs: Int = 2500,
    val selectedConfigId: Long? = null
)
