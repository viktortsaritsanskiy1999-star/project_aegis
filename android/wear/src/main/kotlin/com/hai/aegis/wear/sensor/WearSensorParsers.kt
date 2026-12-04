package com.hai.aegis.wear.sensor

import kotlin.math.round
import kotlin.math.sqrt

/**
 * Pure, deterministic helpers for Samsung Health Sensor SDK v1.4.1 status codes,
 * IBI filtering, diagnostic RMSSD preview, tracker capability selection, and
 * Wear OS API-level runtime permission mapping.
 */
object WearSensorParsers {
    const val PERMISSION_BODY_SENSORS = "android.permission.BODY_SENSORS"
    const val PERMISSION_BODY_SENSORS_BACKGROUND = "android.permission.BODY_SENSORS_BACKGROUND"
    const val PERMISSION_READ_HEART_RATE = "android.permission.health.READ_HEART_RATE"
    const val PERMISSION_READ_OXYGEN_SATURATION = "android.permission.health.READ_OXYGEN_SATURATION"
    const val PERMISSION_READ_HEALTH_DATA_IN_BACKGROUND =
        "android.permission.health.READ_HEALTH_DATA_IN_BACKGROUND"
    const val PERMISSION_POST_NOTIFICATIONS = "android.permission.POST_NOTIFICATIONS"

    // Android 16 / Wear OS 6 (API 36 / BAKLAVA) granular health permission cutoff.
    const val GRANULAR_HEALTH_PERMISSIONS_API_LEVEL = 36

    // Physiologically plausible IBI bounds for raw PPG inter-beat intervals (24–240 bpm).
    const val MIN_VALID_IBI_MS = 250
    const val MAX_VALID_IBI_MS = 2500

    /**
     * Maps `ValueKey.HeartRateSet.HEART_RATE_STATUS` codes from Samsung Health Sensor SDK 1.4.1.
     */
    fun classifyHeartRateStatus(statusCode: Int): Pair<SensorQualityLevel, String> = when (statusCode) {
        1 -> SensorQualityLevel.VALID to "Valid (1)"
        0 -> SensorQualityLevel.INITIALIZING to "Initializing (0)"
        -2 -> SensorQualityLevel.WEAK_SIGNAL to "Movement detected (-2)"
        -3 -> SensorQualityLevel.OFF_BODY to "Off-body / Detached (-3)"
        -8 -> SensorQualityLevel.WEAK_SIGNAL to "Weak signal / Motion (-8)"
        -10 -> SensorQualityLevel.WEAK_SIGNAL to "Too weak / Excessive motion (-10)"
        -999 -> SensorQualityLevel.SENSOR_CONFLICT to "Higher-priority sensor active (-999)"
        else -> SensorQualityLevel.UNKNOWN to "Status ($statusCode)"
    }

    /**
     * Maps `ValueKey.SpO2Set.STATUS` codes from Samsung Health Sensor SDK 1.4.1.
     */
    fun classifySpO2Status(statusCode: Int): Pair<SensorQualityLevel, String> = when (statusCode) {
        2 -> SensorQualityLevel.VALID to "Completed (2)"
        0 -> SensorQualityLevel.INITIALIZING to "Calculating (0)"
        -4 -> SensorQualityLevel.WEAK_SIGNAL to "Device moved (-4)"
        -5 -> SensorQualityLevel.WEAK_SIGNAL to "Low signal quality (-5)"
        -6 -> SensorQualityLevel.TIMEOUT to "Measurement timed out (-6)"
        else -> SensorQualityLevel.UNKNOWN to "Status ($statusCode)"
    }

    /**
     * Returns true when `ValueKey.SpO2Set.STATUS` represents a terminal measurement outcome
     * (completed successfully or stopped with an error/timeout).
     */
    fun isSpO2TerminalStatus(statusCode: Int): Boolean = statusCode == 2 || statusCode < 0

    /**
     * Filters raw IBI values using paired `IBI_STATUS_LIST` flags.
     * Per Samsung SDK 1.4.1 specification, an IBI value is reliable only when:
     *   - corresponding status == 0, AND
     *   - ibiMs is non-zero and within physiological bounds [250..2500] ms.
     * Never fabricates or extrapolates missing values.
     */
    fun extractValidIbiValues(
        ibiList: List<Int>,
        ibiStatusList: List<Int>,
    ): List<Int> {
        val pairCount = minOf(ibiList.size, ibiStatusList.size)
        if (pairCount <= 0) return emptyList()
        val valid = ArrayList<Int>(pairCount)
        for (i in 0 until pairCount) {
            val ibi = ibiList[i]
            val status = ibiStatusList[i]
            if (status == 0 && ibi in MIN_VALID_IBI_MS..MAX_VALID_IBI_MS) {
                valid.add(ibi)
            }
        }
        return valid
    }

    /**
     * Computes a purely diagnostic RMSSD preview (in ms) from consecutive valid IBI readings.
     * Returns null when fewer than 2 valid IBI values are available.
     */
    fun computeDiagnosticRmssdMs(recentValidIbis: List<Int>): Double? {
        if (recentValidIbis.size < 2) return null
        var sumSqDiff = 0.0
        var diffCount = 0
        for (i in 1 until recentValidIbis.size) {
            val diff = (recentValidIbis[i] - recentValidIbis[i - 1]).toDouble()
            sumSqDiff += diff * diff
            diffCount++
        }
        if (diffCount == 0) return null
        val rmssd = sqrt(sumSqDiff / diffCount.toDouble())
        return round(rmssd * 10.0) / 10.0
    }

    /**
     * Prefers `HEART_RATE_CONTINUOUS` (SDK 1.4.1 primary) with fallback to legacy `HEART_RATE`.
     */
    fun selectPreferredHeartRateTracker(supportedTrackerNames: Set<String>): String? = when {
        "HEART_RATE_CONTINUOUS" in supportedTrackerNames -> "HEART_RATE_CONTINUOUS"
        "HEART_RATE" in supportedTrackerNames -> "HEART_RATE"
        else -> null
    }

    /**
     * Prefers `SPO2_ON_DEMAND` (SDK 1.4.1 primary) with fallback to legacy `SPO2`.
     */
    fun selectPreferredSpO2Tracker(supportedTrackerNames: Set<String>): String? = when {
        "SPO2_ON_DEMAND" in supportedTrackerNames -> "SPO2_ON_DEMAND"
        "SPO2" in supportedTrackerNames -> "SPO2"
        else -> null
    }

    fun requiredHeartRatePermission(sdkInt: Int): String =
        if (sdkInt >= GRANULAR_HEALTH_PERMISSIONS_API_LEVEL) {
            PERMISSION_READ_HEART_RATE
        } else {
            PERMISSION_BODY_SENSORS
        }

    fun requiredSpO2Permission(sdkInt: Int): String =
        if (sdkInt >= GRANULAR_HEALTH_PERMISSIONS_API_LEVEL) {
            PERMISSION_READ_OXYGEN_SATURATION
        } else {
            PERMISSION_BODY_SENSORS
        }

    fun requiredBackgroundSensorPermission(sdkInt: Int): String? = when {
        sdkInt >= GRANULAR_HEALTH_PERMISSIONS_API_LEVEL -> PERMISSION_READ_HEALTH_DATA_IN_BACKGROUND
        sdkInt >= 33 -> PERMISSION_BODY_SENSORS_BACKGROUND
        else -> null
    }

    fun requiredPermissionsForApiLevel(sdkInt: Int): List<String> =
        listOf(
            requiredHeartRatePermission(sdkInt),
            requiredSpO2Permission(sdkInt),
        ).distinct()

    /**
     * Background health permissions must be requested in a second step AFTER foreground
     * sensor permissions are granted (Android 13+ / Wear OS 6 platform rule).
     */
    fun backgroundStepPermissionsForApiLevel(sdkInt: Int): List<String> = buildList {
        requiredBackgroundSensorPermission(sdkInt)?.let { add(it) }
        if (sdkInt >= 33) {
            add(PERMISSION_POST_NOTIFICATIONS)
        }
    }
}
