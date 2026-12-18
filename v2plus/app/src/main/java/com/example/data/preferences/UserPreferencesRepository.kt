package com.example.data.preferences

import android.content.Context
import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.booleanPreferencesKey
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.emptyPreferences
import androidx.datastore.preferences.core.intPreferencesKey
import androidx.datastore.preferences.core.longPreferencesKey
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.datastore.preferences.core.stringSetPreferencesKey
import androidx.datastore.preferences.preferencesDataStore
import com.example.data.model.AppLanguage
import com.example.data.model.AppThemeMode
import com.example.data.model.ConnectionMode
import com.example.data.model.UserPreferences
import dagger.hilt.android.qualifiers.ApplicationContext
import java.io.IOException
import javax.inject.Inject
import javax.inject.Singleton
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.catch
import kotlinx.coroutines.flow.map

private val Context.dataStore: DataStore<Preferences> by preferencesDataStore(name = "noraray_prefs")

@Singleton
class UserPreferencesRepository @Inject constructor(
    @ApplicationContext private val context: Context
) {
    private object Keys {
        val LANGUAGE = stringPreferencesKey("language")
        val THEME_MODE = stringPreferencesKey("theme_mode")
        val AUTO_PING = booleanPreferencesKey("auto_ping_on_import")
        val AUTO_SORT = booleanPreferencesKey("auto_sort_by_ping")
        val AUTO_CONNECT = booleanPreferencesKey("auto_connect_enabled")
        val CONNECTION_MODE = stringPreferencesKey("connection_mode")
        val EXCLUDED_APPS = stringSetPreferencesKey("excluded_app_packages")
        val PING_TIMEOUT_MS = intPreferencesKey("ping_timeout_ms")
        val SELECTED_CONFIG_ID = longPreferencesKey("selected_config_id")
    }

    val preferencesFlow: Flow<UserPreferences> = context.dataStore.data
        .catch { exception ->
            if (exception is IOException) {
                emit(emptyPreferences())
            } else {
                throw exception
            }
        }
        .map { prefs ->
            val lang = runCatching {
                AppLanguage.valueOf(prefs[Keys.LANGUAGE] ?: AppLanguage.FA.name)
            }.getOrDefault(AppLanguage.FA)

            val theme = runCatching {
                AppThemeMode.valueOf(prefs[Keys.THEME_MODE] ?: AppThemeMode.SYSTEM.name)
            }.getOrDefault(AppThemeMode.SYSTEM)

            val connMode = runCatching {
                ConnectionMode.valueOf(prefs[Keys.CONNECTION_MODE] ?: ConnectionMode.TUN_AND_PROXY.name)
            }.getOrDefault(ConnectionMode.TUN_AND_PROXY)

            UserPreferences(
                language = lang,
                themeMode = theme,
                autoPingOnImport = prefs[Keys.AUTO_PING] ?: false,
                autoSortByPing = prefs[Keys.AUTO_SORT] ?: true,
                autoConnectEnabled = prefs[Keys.AUTO_CONNECT] ?: false,
                connectionMode = connMode,
                excludedAppPackages = prefs[Keys.EXCLUDED_APPS] ?: emptySet(),
                pingTimeoutMs = (prefs[Keys.PING_TIMEOUT_MS] ?: 5500).coerceIn(3000, 10000),
                selectedConfigId = prefs[Keys.SELECTED_CONFIG_ID]
            )
        }

    suspend fun setLanguage(language: AppLanguage) {
        context.dataStore.edit { it[Keys.LANGUAGE] = language.name }
    }

    suspend fun setThemeMode(themeMode: AppThemeMode) {
        context.dataStore.edit { it[Keys.THEME_MODE] = themeMode.name }
    }

    suspend fun setAutoPingOnImport(enabled: Boolean) {
        context.dataStore.edit { it[Keys.AUTO_PING] = enabled }
    }

    suspend fun setAutoSortByPing(enabled: Boolean) {
        context.dataStore.edit { it[Keys.AUTO_SORT] = enabled }
    }

    suspend fun toggleAutoConnect(): Boolean =
        context.dataStore.edit { prefs ->
            prefs[Keys.AUTO_CONNECT] = prefs[Keys.AUTO_CONNECT] != true
        }[Keys.AUTO_CONNECT] == true

    suspend fun setConnectionMode(mode: ConnectionMode) {
        context.dataStore.edit { it[Keys.CONNECTION_MODE] = mode.name }
    }

    suspend fun setExcludedAppPackages(packages: Set<String>) {
        context.dataStore.edit { it[Keys.EXCLUDED_APPS] = packages }
    }

    suspend fun toggleExcludedApp(packageName: String) {
        context.dataStore.edit { prefs ->
            val current = prefs[Keys.EXCLUDED_APPS] ?: emptySet()
            prefs[Keys.EXCLUDED_APPS] = if (packageName in current) {
                current - packageName
            } else {
                current + packageName
            }
        }
    }

    suspend fun setPingTimeoutMs(timeoutMs: Int) {
        context.dataStore.edit { it[Keys.PING_TIMEOUT_MS] = timeoutMs.coerceIn(3000, 10000) }
    }

    suspend fun setSelectedConfigId(configId: Long?) {
        context.dataStore.edit {
            if (configId == null) {
                it.remove(Keys.SELECTED_CONFIG_ID)
            } else {
                it[Keys.SELECTED_CONFIG_ID] = configId
            }
        }
    }
}
