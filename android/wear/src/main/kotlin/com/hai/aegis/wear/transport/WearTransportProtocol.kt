package com.hai.aegis.wear.transport

import org.json.JSONArray
import org.json.JSONObject

/**
 * S4-B Wear OS <-> Phone Data Layer transport protocol (pure Kotlin / org.json).
 *
 * Strictly scoped to:
 * - Heart Rate Continuous (`heart_rate`)
 * - IBI / diagnostic non-validated RMSSD (carried on HR records)
 * - SpO2 On-Demand (`spo2`)
 *
 * NO clinical thresholds, NO Mode 2 triggers, NO Workout/Recovery state machines.
 */
object WearTransportPaths {
    const val SCHEMA_VERSION = 1

    const val CAPABILITY_WATCH_SENSOR_NODE = "aegis_wear_sensor_node_v1"
    const val CAPABILITY_PHONE_RELAY_NODE = "aegis_phone_relay_node_v1"

    // Phone -> Watch
    const val PATH_COMMAND_MESSAGE = "/aegis/s4b/command"
    const val PATH_COMMAND_STATE = "/aegis/s4b/command_state"
    const val PATH_TELEMETRY_ACK = "/aegis/s4b/telemetry_ack"

    // Watch -> Phone
    const val PATH_ACK_MESSAGE = "/aegis/s4b/ack"
    const val PATH_ACK_DATA_PREFIX = "/aegis/s4b/ack_state/"
    const val PATH_TELEMETRY_BATCH = "/aegis/s4b/telemetry_batch"
    const val PATH_TELEMETRY_PENDING_PREFIX = "/aegis/s4b/telemetry_pending/"

    const val DATA_KEY_PAYLOAD_JSON = "payload_json"
    const val DATA_KEY_UPDATED_AT_MS = "updated_at_ms"

    // Matches Backend Mode 2 live staleness boundary (180 seconds)
    const val LIVE_FRESHNESS_MAX_AGE_MS = 180_000L

    // Default HR flush cadence in background FGS (seconds)
    const val DEFAULT_FLUSH_CADENCE_SEC = 60
    const val MIN_FLUSH_CADENCE_SEC = 15
    const val MAX_FLUSH_CADENCE_SEC = 600
}

enum class WearCommandType {
    START_HR_MONITORING,
    STOP_HR_MONITORING,
    FLUSH_HR,
    MEASURE_SPO2,
    CANCEL_SPO2,
    PING_STATUS,
    RESET_PATIENT_BINDING;

    companion object {
        fun fromWire(raw: String?): WearCommandType? =
            entries.firstOrNull { it.name.equals(raw?.trim(), ignoreCase = true) }
    }
}

data class WearCommand(
    val commandId: String,
    val commandSeq: Long,
    val commandType: WearCommandType,
    val patientHash: String,
    val issuedAtUtcMs: Long,
    val expiresAtUtcMs: Long,
    val cadenceSeconds: Int = WearTransportPaths.DEFAULT_FLUSH_CADENCE_SEC,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("schema_version", WearTransportPaths.SCHEMA_VERSION)
        put("command_id", commandId)
        put("command_seq", commandSeq)
        put("command_type", commandType.name)
        put("patient_hash", patientHash)
        put("issued_at_utc_ms", issuedAtUtcMs)
        put("expires_at_utc_ms", expiresAtUtcMs)
        put("cadence_seconds", cadenceSeconds)
    }

    companion object {
        fun fromJson(raw: String): WearCommand? {
            return try {
                val obj = JSONObject(raw)
                val id = obj.optString("command_id", "").trim()
                val type = WearCommandType.fromWire(obj.optString("command_type", ""))
                val patientHash = obj.optString("patient_hash", "").trim()
                val issuedAt = obj.optLong("issued_at_utc_ms", 0L)
                val expiresAt = obj.optLong("expires_at_utc_ms", 0L)
                if (id.isEmpty() || type == null || issuedAt <= 0L || expiresAt <= 0L) {
                    return null
                }
                val rawCadence = obj.optInt("cadence_seconds", WearTransportPaths.DEFAULT_FLUSH_CADENCE_SEC)
                WearCommand(
                    commandId = id,
                    commandSeq = obj.optLong("command_seq", 0L),
                    commandType = type,
                    patientHash = patientHash,
                    issuedAtUtcMs = issuedAt,
                    expiresAtUtcMs = expiresAt,
                    cadenceSeconds = rawCadence.coerceIn(
                        WearTransportPaths.MIN_FLUSH_CADENCE_SEC,
                        WearTransportPaths.MAX_FLUSH_CADENCE_SEC,
                    ),
                )
            } catch (_: Throwable) {
                null
            }
        }
    }
}

data class WearCommandAck(
    val commandId: String,
    val commandType: String,
    val patientHash: String,
    val status: String,
    val detail: String,
    val hrActive: Boolean,
    val spo2Active: Boolean,
    val screenInteractive: Boolean,
    val timestampUtcMs: Long,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("schema_version", WearTransportPaths.SCHEMA_VERSION)
        put("command_id", commandId)
        put("command_type", commandType)
        put("patient_hash", patientHash)
        put("status", status)
        put("detail", detail)
        put("hr_active", hrActive)
        put("spo2_active", spo2Active)
        put("screen_interactive", screenInteractive)
        put("timestamp_utc_ms", timestampUtcMs)
    }
}

data class WearTelemetryRecord(
    val recordId: String,
    val metricType: String, // "heart_rate" | "spo2"
    val measuredAtUtcMs: Long,
    val pulseBpm: Int? = null,
    val spo2Percent: Int? = null,
    val unit: String,
    val sensorStatusCode: Int,
    val sensorQuality: String,
    val ibiMsList: List<Int> = emptyList(),
    val ibiValidCount: Int = 0,
    val diagnosticRmssdMs: Double? = null,
    val accuracyFlag: Int? = null,
    val commandId: String? = null,
    val screenInteractiveAtCapture: Boolean = false,
    val watchModel: String = "",
) {
    fun toJson(sentAtUtcMs: Long): JSONObject = JSONObject().apply {
        put("record_id", recordId)
        put("metric_type", metricType)
        put("measured_at_utc_ms", measuredAtUtcMs)
        put("delivery_mode", classifyDeliveryMode(measuredAtUtcMs, sentAtUtcMs))
        if (pulseBpm != null) put("pulse_bpm", pulseBpm)
        if (spo2Percent != null) put("spo2_percent", spo2Percent)
        put("unit", unit)
        put("sensor_status_code", sensorStatusCode)
        put("sensor_quality", sensorQuality)
        if (ibiMsList.isNotEmpty()) {
            val arr = JSONArray()
            ibiMsList.forEach { arr.put(it) }
            put("ibi_ms_list", arr)
        }
        put("ibi_valid_count", ibiValidCount)
        if (diagnosticRmssdMs != null) {
            put("diagnostic_rmssd_ms", diagnosticRmssdMs)
            // Explicitly non-clinical diagnostic preview in S4-B
            put("diagnostic_rmssd_clinical_validated", false)
        }
        if (accuracyFlag != null) put("accuracy_flag", accuracyFlag)
        if (!commandId.isNullOrBlank()) put("command_id", commandId)
        put("screen_interactive_at_capture", screenInteractiveAtCapture)
        put("watch_model", watchModel)
    }

    companion object {
        fun classifyDeliveryMode(measuredAtUtcMs: Long, sentAtUtcMs: Long): String {
            val ageMs = sentAtUtcMs - measuredAtUtcMs
            return if (ageMs in -60_000L..WearTransportPaths.LIVE_FRESHNESS_MAX_AGE_MS) {
                "live"
            } else {
                "delayed_batch"
            }
        }

        fun buildHeartRateRecordId(patientHash: String, measuredAtUtcMs: Long, bpm: Int): String =
            "wsdk:hr:${patientHash.ifBlank { "unbound" }}:$measuredAtUtcMs:$bpm"

        fun buildSpO2RecordId(patientHash: String, measuredAtUtcMs: Long, spo2Percent: Int): String =
            "wsdk:spo2:${patientHash.ifBlank { "unbound" }}:$measuredAtUtcMs:$spo2Percent"

        fun fromJson(obj: JSONObject): WearTelemetryRecord? {
            return try {
                val id = obj.optString("record_id", "").trim()
                val metricType = obj.optString("metric_type", "").trim()
                val measuredAt = obj.optLong("measured_at_utc_ms", 0L)
                if (id.isEmpty() || metricType.isEmpty() || measuredAt <= 0L) return null
                val ibiArr = obj.optJSONArray("ibi_ms_list")
                val ibis = if (ibiArr != null) {
                    (0 until ibiArr.length()).map { ibiArr.optInt(it) }.filter { it > 0 }
                } else {
                    emptyList()
                }
                WearTelemetryRecord(
                    recordId = id,
                    metricType = metricType,
                    measuredAtUtcMs = measuredAt,
                    pulseBpm = if (obj.has("pulse_bpm") && !obj.isNull("pulse_bpm")) obj.optInt("pulse_bpm") else null,
                    spo2Percent = if (obj.has("spo2_percent") && !obj.isNull("spo2_percent")) obj.optInt("spo2_percent") else null,
                    unit = obj.optString("unit", if (metricType == "spo2") "%" else "bpm"),
                    sensorStatusCode = obj.optInt("sensor_status_code", 0),
                    sensorQuality = obj.optString("sensor_quality", "unknown"),
                    ibiMsList = ibis,
                    ibiValidCount = obj.optInt("ibi_valid_count", ibis.size),
                    diagnosticRmssdMs = if (obj.has("diagnostic_rmssd_ms") && !obj.isNull("diagnostic_rmssd_ms")) {
                        obj.optDouble("diagnostic_rmssd_ms")
                    } else {
                        null
                    },
                    accuracyFlag = if (obj.has("accuracy_flag") && !obj.isNull("accuracy_flag")) {
                        obj.optInt("accuracy_flag")
                    } else {
                        null
                    },
                    commandId = obj.optString("command_id", "").ifBlank { null },
                    screenInteractiveAtCapture = obj.optBoolean("screen_interactive_at_capture", false),
                    watchModel = obj.optString("watch_model", ""),
                )
            } catch (_: Throwable) {
                null
            }
        }
    }
}

enum class CommandValidationStatus {
    ACCEPT,
    REJECT_DUPLICATE,
    REJECT_EXPIRED,
    REJECT_STALE_SEQ,
    REJECT_PATIENT_MISMATCH,
}

/**
 * Pure, deterministic guard against duplicate commands, expired commands,
 * out-of-order stale sequence numbers, and cross-patient command pollution.
 */
object WearCommandGuard {
    fun evaluate(
        command: WearCommand,
        nowUtcMs: Long,
        boundPatientHash: String?,
        lastAppliedSeq: Long,
        processedCommandIds: Set<String>,
    ): CommandValidationStatus {
        if (command.commandId in processedCommandIds) {
            return CommandValidationStatus.REJECT_DUPLICATE
        }
        if (nowUtcMs > command.expiresAtUtcMs) {
            return CommandValidationStatus.REJECT_EXPIRED
        }
        if (command.commandType == WearCommandType.RESET_PATIENT_BINDING) {
            return CommandValidationStatus.ACCEPT
        }
        if (!boundPatientHash.isNullOrBlank()) {
            if (command.commandType != WearCommandType.PING_STATUS &&
                (command.patientHash.isBlank() || command.patientHash != boundPatientHash)
            ) {
                return CommandValidationStatus.REJECT_PATIENT_MISMATCH
            }
        }
        if (command.commandSeq > 0L && command.commandSeq <= lastAppliedSeq) {
            return CommandValidationStatus.REJECT_STALE_SEQ
        }
        return CommandValidationStatus.ACCEPT
    }
}

/**
 * Pure state machine governing automatic Heart Rate resumption after any
 * on-demand SpO2 lifecycle event (completion, movement, low signal, timeout, cancel, error).
 */
class SpO2ResumeCoordinator {
    var shouldResumeHrAfterSpO2: Boolean = false
        private set

    var activeSpO2CommandId: String? = null
        private set

    fun onSpO2Requested(hrWasActive: Boolean, commandId: String?) {
        // Preserve true if HR was already scheduled to resume from an interrupted attempt.
        shouldResumeHrAfterSpO2 = shouldResumeHrAfterSpO2 || hrWasActive
        activeSpO2CommandId = commandId
    }

    /**
     * Called on any terminal SpO2 outcome (Completed, Moved, LowSignal, Timeout, Cancelled, Error).
     * Returns true iff HR monitoring must be automatically resumed.
     */
    fun consumeResumeDecisionOnSpO2Finished(): Boolean {
        val resume = shouldResumeHrAfterSpO2
        shouldResumeHrAfterSpO2 = false
        activeSpO2CommandId = null
        return resume
    }

    fun reset() {
        shouldResumeHrAfterSpO2 = false
        activeSpO2CommandId = null
    }
}
