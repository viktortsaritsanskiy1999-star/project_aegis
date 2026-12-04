package com.hai.aegis.wear.sensor

/**
 * S4-A Samsung Health Sensor SDK diagnostic state models.
 *
 * Strictly sensor-execution / diagnostic models: NO clinical thresholds,
 * NO Mode 2 triggers, NO Workout/Recovery state machines, NO network calls.
 */

enum class SdkConnectionState {
    DISCONNECTED,
    CONNECTING,
    CONNECTED,
    CONNECTION_FAILED,
}

enum class SensorQualityLevel {
    VALID,
    INITIALIZING,
    WEAK_SIGNAL,
    OFF_BODY,
    SENSOR_CONFLICT,
    TIMEOUT,
    UNKNOWN,
}

data class PermissionStatus(
    val heartRatePermission: String,
    val heartRateGranted: Boolean,
    val spo2Permission: String,
    val spo2Granted: Boolean,
    val backgroundSensorPermission: String? = null,
    val backgroundSensorGranted: Boolean = true,
) {
    val allRequiredGranted: Boolean
        get() = heartRateGranted && spo2Granted

    val allBackgroundGranted: Boolean
        get() = allRequiredGranted && backgroundSensorGranted
}

data class TrackerAvailability(
    val serviceVersion: String? = null,
    val supportedTrackers: List<String> = emptyList(),
    val heartRateTrackerType: String? = null,
    val spo2TrackerType: String? = null,
) {
    val hasHeartRate: Boolean
        get() = heartRateTrackerType != null

    /**
     * Samsung Health Sensor SDK delivers IBI_LIST / IBI_STATUS_LIST inside Heart Rate DataPoints.
     */
    val hasIbiCapableHr: Boolean
        get() = heartRateTrackerType != null

    val hasSpO2: Boolean
        get() = spo2TrackerType != null
}

data class HeartRateReading(
    val bpm: Int?,
    val statusCode: Int,
    val statusLabel: String,
    val quality: SensorQualityLevel,
    val rawIbiMsList: List<Int>,
    val rawIbiStatusList: List<Int>,
    val validIbiMsList: List<Int>,
    val diagnosticRmssdMs: Double?,
    val totalValidIbiCount: Int,
    val timestampEpochMs: Long,
    val sampleCount: Long,
)

data class SpO2Reading(
    val spo2Percent: Int?,
    val statusCode: Int,
    val statusLabel: String,
    val quality: SensorQualityLevel,
    val heartRateBpm: Int?,
    val accuracyFlag: Int?,
    val timestampEpochMs: Long,
    val isComplete: Boolean,
    val isTerminal: Boolean,
)

data class SdkErrorInfo(
    val code: String,
    val message: String,
    val developerModeHint: Boolean = false,
    val hasResolution: Boolean = false,
)

data class SensorDiagnosticsSnapshot(
    val connectionState: SdkConnectionState = SdkConnectionState.DISCONNECTED,
    val permissions: PermissionStatus,
    val availability: TrackerAvailability = TrackerAvailability(),
    val isHeartRateTracking: Boolean = false,
    val isSpO2Measuring: Boolean = false,
    val lastHeartRate: HeartRateReading? = null,
    val lastSpO2: SpO2Reading? = null,
    val lastFlushStatus: String? = null,
    val lastError: SdkErrorInfo? = null,
)
