package com.example.ui.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Shapes
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.Immutable
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import com.example.data.model.AppThemeMode

@Immutable
data class NoraRayExtendedColors(
    val pingGood: Color,
    val pingMedium: Color,
    val pingSlow: Color,
    val pingMuted: Color,
    val cardBorder: Color,
    val glowPrimary: Color,
    val glowSecondary: Color
)

private val DarkExtendedColors = NoraRayExtendedColors(
    pingGood = PingGoodDark,
    pingMedium = PingMediumDark,
    pingSlow = PingSlowDark,
    pingMuted = PingMutedDark,
    cardBorder = DarkBorder,
    glowPrimary = TealPrimaryDark,
    glowSecondary = SkySecondaryDark
)

private val LightExtendedColors = NoraRayExtendedColors(
    pingGood = PingGoodLight,
    pingMedium = PingMediumLight,
    pingSlow = PingSlowLight,
    pingMuted = PingMutedLight,
    cardBorder = LightBorder,
    glowPrimary = TealPrimaryLight,
    glowSecondary = SkySecondaryLight
)

val LocalExtendedColors = staticCompositionLocalOf { DarkExtendedColors }

private val NoraRayDarkScheme = darkColorScheme(
    primary = TealPrimaryDark,
    onPrimary = TealOnPrimaryDark,
    primaryContainer = TealContainerDark,
    onPrimaryContainer = TealOnContainerDark,
    secondary = SkySecondaryDark,
    onSecondary = SkyOnSecondaryDark,
    secondaryContainer = SkyContainerDark,
    onSecondaryContainer = SkyOnContainerDark,
    tertiary = IndigoTertiaryDark,
    background = DarkCanvas,
    onBackground = DarkTextPrimary,
    surface = DarkSurface,
    onSurface = DarkTextPrimary,
    surfaceVariant = DarkSurfaceElevated,
    onSurfaceVariant = DarkTextSecondary,
    surfaceContainerLowest = DarkCanvas,
    surfaceContainerLow = DarkSurface,
    surfaceContainer = DarkSurfaceElevated,
    surfaceContainerHigh = DarkSurfaceHighest,
    outline = DarkBorder,
    outlineVariant = DarkBorder.copy(alpha = 0.6f),
    error = ErrorDark,
    errorContainer = ErrorContainerDark
)

private val NoraRayLightScheme = lightColorScheme(
    primary = TealPrimaryLight,
    onPrimary = TealOnPrimaryLight,
    primaryContainer = TealContainerLight,
    onPrimaryContainer = TealOnContainerLight,
    secondary = SkySecondaryLight,
    onSecondary = SkyOnSecondaryLight,
    secondaryContainer = SkyContainerLight,
    onSecondaryContainer = SkyOnContainerLight,
    tertiary = IndigoTertiaryLight,
    background = LightCanvas,
    onBackground = LightTextPrimary,
    surface = LightSurface,
    onSurface = LightTextPrimary,
    surfaceVariant = LightSurfaceElevated,
    onSurfaceVariant = LightTextSecondary,
    surfaceContainerLowest = LightSurface,
    surfaceContainerLow = LightSurfaceElevated,
    surfaceContainer = LightSurface,
    surfaceContainerHigh = LightSurfaceHighest,
    outline = LightBorder,
    outlineVariant = LightBorder.copy(alpha = 0.7f),
    error = ErrorLight,
    errorContainer = ErrorContainerLight
)

val NoraRayShapes = Shapes(
    small = RoundedCornerShape(12.dp),
    medium = RoundedCornerShape(18.dp),
    large = RoundedCornerShape(24.dp),
    extraLarge = RoundedCornerShape(32.dp)
)

@Composable
fun NoraRayTheme(
    themeMode: AppThemeMode = AppThemeMode.SYSTEM,
    usePersianArabicFont: Boolean = true,
    content: @Composable () -> Unit
) {
    val isDark = when (themeMode) {
        AppThemeMode.SYSTEM -> isSystemInDarkTheme()
        AppThemeMode.DARK -> true
        AppThemeMode.LIGHT -> false
    }

    val colorScheme = if (isDark) NoraRayDarkScheme else NoraRayLightScheme
    val extended = if (isDark) DarkExtendedColors else LightExtendedColors
    val typography = if (usePersianArabicFont) NoraRayTypography else NoraRaySystemTypography

    CompositionLocalProvider(LocalExtendedColors provides extended) {
        MaterialTheme(
            colorScheme = colorScheme,
            typography = typography,
            shapes = NoraRayShapes,
            content = content
        )
    }
}
