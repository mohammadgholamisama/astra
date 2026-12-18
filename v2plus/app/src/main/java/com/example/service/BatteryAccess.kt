package com.example.service

import android.content.Context
import android.os.PowerManager

internal fun Context.hasUnrestrictedBatteryAccess(): Boolean =
    getSystemService(PowerManager::class.java)?.isIgnoringBatteryOptimizations(packageName) == true
