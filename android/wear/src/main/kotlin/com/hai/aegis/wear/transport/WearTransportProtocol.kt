package com.hai.aegis.wear.transport

import org.json.JSONArray
import org.json.JSONObject

/**
 * Safely reads an optional string from Android `org.json.JSONObject`, treating both
 * `JSONObject.NULL` and literal `"null"` / blank strings as `null`.
 */
fun JSONObject.optNonNullString(key: String): String? {
    if (!has(key) || isNull(key)) return null
    val raw = optString(key, "").trim()
    if (raw.isEmpty() || raw.equals("null", ignoreCase = true)) return null
    return raw
}

fun sanitizeNullableField(raw: String?): String? {
    val clean = raw?.trim() ?: return null
    if (clean.isEmpty() || clean.equals("null", ignoreCase = true)) return null
    return clean
}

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
    const val PATH_WORKOUT_REPLY_ACK = "/aegis/s4b/workout_reply_ack"
    const val PATH_WORKOUT_FINISH_ACK = "/aegis/s4b/workout_finish_ack"

    // Watch -> Phone
    const val PATH_ACK_MESSAGE = "/aegis/s4b/ack"
    const val PATH_ACK_DATA_PREFIX = "/aegis/s4b/ack_state/"
    const val PATH_TELEMETRY_BATCH = "/aegis/s4b/telemetry_batch"
    const val PATH_TELEMETRY_PENDING_PREFIX = "/aegis/s4b/telemetry_pending/"
    const val PATH_LIVE_BPM = "/aegis/s4b/live_bpm"
    const val PATH_WORKOUT_REPLY_MESSAGE = "/aegis/s4b/workout_reply"
    const val PATH_WORKOUT_REPLY_DATA = "/aegis/s4b/workout_reply_state/latest"
    const val PATH_WORKOUT_FINISH_MESSAGE = "/aegis/s4b/workout_finish"
    const val PATH_WORKOUT_FINISH_DATA = "/aegis/s4b/workout_finish_state/latest"

    const val DATA_KEY_PAYLOAD_JSON = "payload_json"
    const val DATA_KEY_UPDATED_AT_MS = "updated_at_ms"

    // Matches Backend Mode 2 live staleness boundary (180 seconds)
    const val LIVE_FRESHNESS_MAX_AGE_MS = 180_000L

    // HR-02: Routine scheduled packet tail freshness boundary (600 seconds)
    const val SCHEDULED_BATCH_MAX_TAIL_AGE_MS = 600_000L

    // HR-02 target batch delivery cadence (normal=300s, workout=60s, recovery=120/300s, mode2=30s)
    const val DEFAULT_FLUSH_CADENCE_SEC = 300
    const val MIN_FLUSH_CADENCE_SEC = 15
    const val MAX_FLUSH_CADENCE_SEC = 600

    // Technical BPM admissibility range
    const val PULSE_MIN_BPM = 20
    const val PULSE_MAX_BPM = 300
}

enum class WearCommandType {
    START_HR_MONITORING,
    STOP_HR_MONITORING,
    FLUSH_HR,
    MEASURE_SPO2,
    CANCEL_SPO2,
    PING_STATUS,
    RESET_PATIENT_BINDING,
    SET_MONITORING_MODE,
    SHOW_WORKOUT_CONFIRMATION,
    DISMISS_WORKOUT_CONFIRMATION,
    POLL_LIVE_BPM,
    STOP_LIVE_BPM;

    companion object {
        fun fromWire(raw: String?): WearCommandType? =
            entries.firstOrNull { it.name.equals(raw?.trim(), ignoreCase = true) }
    }
}

data class WearObservationThresholds(
    val minBpm: Int = 45,
    val maxBpm: Int = 115,
    val spikeDeltaBpm: Int = 25,
    val criticalLowBpm: Int = 40,
    val criticalHighBpm: Int = 140,
    val source: String = "fallback",
    val referenceBaselineBpm: Int? = null,
    val referenceBaselineSource: String = "unavailable",
    val referenceBaselineOrigin: String? = null,
    val authoritativeParametersAvailable: Boolean = false,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("min_bpm", minBpm)
        put("max_bpm", maxBpm)
        put("spike_delta_bpm", spikeDeltaBpm)
        put("critical_low_bpm", criticalLowBpm)
        put("critical_high_bpm", criticalHighBpm)
        put("source", source)
        if (referenceBaselineBpm != null) put("reference_baseline_bpm", referenceBaselineBpm)
        put("reference_baseline_source", referenceBaselineSource)
        if (!referenceBaselineOrigin.isNullOrBlank()) put("reference_baseline_origin", referenceBaselineOrigin)
        put("authoritative_parameters_available", authoritativeParametersAvailable)
    }

    companion object {
        fun fromJson(obj: JSONObject?): WearObservationThresholds? {
            if (obj == null) return null
            val minBpm = obj.optInt("min_bpm", 45)
            val maxBpm = obj.optInt("max_bpm", 115)
            val spikeDelta = obj.optInt("spike_delta_bpm", 25)
            val critLow = obj.optInt("critical_low_bpm", 40)
            val critHigh = obj.optInt("critical_high_bpm", 140)
            val refBase = if (obj.has("reference_baseline_bpm") && !obj.isNull("reference_baseline_bpm")) {
                obj.optInt("reference_baseline_bpm", -1).takeIf {
                    it in WearTransportPaths.PULSE_MIN_BPM..WearTransportPaths.PULSE_MAX_BPM
                }
            } else {
                null
            }
            val refSrc = obj.optString(
                "reference_baseline_source",
                if (refBase != null) "authoritative_clinical_baseline" else "unavailable",
            ).trim().ifBlank { "unavailable" }
            val refOrigin = obj.optNonNullString("reference_baseline_origin")
            val authAvail = obj.optBoolean(
                "authoritative_parameters_available",
                obj.optString("source", "fallback") == "pro" && refBase != null,
            )
            return WearObservationThresholds(
                minBpm = minBpm.coerceIn(30, 100),
                maxBpm = maxBpm.coerceIn(70, 220),
                spikeDeltaBpm = spikeDelta.coerceIn(10, 100),
                criticalLowBpm = critLow.coerceIn(25, 60),
                criticalHighBpm = critHigh.coerceIn(100, 220),
                source = obj.optString("source", "fallback"),
                referenceBaselineBpm = refBase,
                referenceBaselineSource = refSrc,
                referenceBaselineOrigin = refOrigin,
                authoritativeParametersAvailable = authAvail,
            )
        }
    }
}

data class WearWorkoutConfirmationRequest(
    val requestId: String,
    val episodeId: String,
    val triggerPulse: Int,
    val baselinePulse: Int,
    val measuredAtUtcMs: Long,
    val expiresAtUtcMs: Long,
    val emergencyChatId: String?,
) {
    companion object {
        fun fromExtra(obj: JSONObject?): WearWorkoutConfirmationRequest? {
            if (obj == null) return null
            val reqId = obj.optString("request_id", "").trim()
            val epId = obj.optString("episode_id", "").trim()
            val triggerPulse = obj.optInt("trigger_pulse", 0)
            val expiresAt = obj.optLong("expires_at_utc_ms", 0L)
            if (reqId.isEmpty() || epId.isEmpty() || triggerPulse <= 0 || expiresAt <= 0L) return null
            return WearWorkoutConfirmationRequest(
                requestId = reqId,
                episodeId = epId,
                triggerPulse = triggerPulse,
                baselinePulse = obj.optInt("baseline_pulse", 70),
                measuredAtUtcMs = obj.optLong("measured_at_utc_ms", System.currentTimeMillis()),
                expiresAtUtcMs = expiresAt,
                emergencyChatId = obj.optNonNullString("emergency_chat_id"),
            )
        }
    }
}

data class WearWorkoutConfirmationReply(
    val requestId: String,
    val episodeId: String,
    val isWorkout: Boolean,
    val patientHash: String,
    val answeredAtUtcMs: Long,
    val expiresAtUtcMs: Long = 0L,
    val surface: String = "wear_notification",
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("schema_version", WearTransportPaths.SCHEMA_VERSION)
        put("request_id", requestId)
        put("episode_id", episodeId)
        put("is_workout", isWorkout)
        put("patient_hash", patientHash)
        put("answered_at_utc_ms", answeredAtUtcMs)
        if (expiresAtUtcMs > 0L) put("expires_at_utc_ms", expiresAtUtcMs)
        put("surface", surface)
    }
}

data class WearWorkoutFinishRequest(
    val sessionId: String,
    val cycleId: String?,
    val patientHash: String,
    val idempotencyKey: String,
    val requestedAtUtcMs: Long,
    val surface: String = "wear_workout_screen",
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("schema_version", WearTransportPaths.SCHEMA_VERSION)
        put("session_id", sessionId)
        sanitizeNullableField(cycleId)?.let { put("cycle_id", it) }
        put("patient_hash", patientHash)
        put("idempotency_key", idempotencyKey)
        put("requested_at_utc_ms", requestedAtUtcMs)
        put("surface", surface)
    }
}

data class WearWorkoutSeedStats(
    val minBpm: Int,
    val maxBpm: Int,
    val sumBpm: Long,
    val count: Int,
    val earliestMeasuredAtUtcMs: Long = 0L,
    val lastMeasuredAtUtcMs: Long = 0L,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("min_bpm", minBpm)
        put("max_bpm", maxBpm)
        put("sum_bpm", sumBpm)
        put("count", count)
        if (earliestMeasuredAtUtcMs > 0L) put("earliest_measured_at_utc_ms", earliestMeasuredAtUtcMs)
        if (lastMeasuredAtUtcMs > 0L) put("last_measured_at_utc_ms", lastMeasuredAtUtcMs)
    }

    companion object {
        fun fromJson(obj: JSONObject?): WearWorkoutSeedStats? {
            if (obj == null) return null
            val count = obj.optInt("count", 0)
            val minBpm = obj.optInt("min_bpm", 0)
            val maxBpm = obj.optInt("max_bpm", 0)
            val sumBpm = obj.optLong("sum_bpm", 0L)
            if (count <= 0 ||
                minBpm !in WearTransportPaths.PULSE_MIN_BPM..WearTransportPaths.PULSE_MAX_BPM ||
                maxBpm !in WearTransportPaths.PULSE_MIN_BPM..WearTransportPaths.PULSE_MAX_BPM ||
                maxBpm < minBpm ||
                sumBpm <= 0L
            ) {
                return null
            }
            return WearWorkoutSeedStats(
                minBpm = minBpm,
                maxBpm = maxBpm,
                sumBpm = sumBpm,
                count = count,
                earliestMeasuredAtUtcMs = obj.optLong("earliest_measured_at_utc_ms", 0L).coerceAtLeast(0L),
                lastMeasuredAtUtcMs = obj.optLong("last_measured_at_utc_ms", 0L).coerceAtLeast(0L),
            )
        }
    }
}

data class WearHrPriorityDecision(
    val isValidMeasurement: Boolean,
    val isHardCritical: Boolean,
    val isAuthoritativeDeviation: Boolean,
    val shouldPriorityFlushNow: Boolean,
)

/**
 * HR-02 Clean Telemetry Priority-Flush Evaluator.
 *
 * CRITICAL INVARIANTS:
 * - EVERY technically valid HR measurement (`20..300 BPM`, `status == 1`) is ALWAYS queued
 *   and delivered intact to Phone -> Backend. This guard NEVER drops normal readings,
 *   NEVER drops critical peaks due to cooldown, and NEVER computes a local rolling baseline.
 * - Uses ONLY read-only Backend parameters (`thresholds` + authoritative `referenceBaselineBpm`).
 * - Priority flush throttle (`priorityFlushThrottleMs`, default 15s) ONLY throttles redundant
 *   immediate Bluetooth flush calls while keeping ALL raw measurements in the outbound queue.
 */
object WearAnomalyObservationGuard {
    fun isTechnicallyValidBpm(bpm: Int): Boolean =
        bpm in WearTransportPaths.PULSE_MIN_BPM..WearTransportPaths.PULSE_MAX_BPM

    fun isHardCritical(bpm: Int, thresholds: WearObservationThresholds): Boolean {
        if (!isTechnicallyValidBpm(bpm)) return false
        return bpm <= thresholds.criticalLowBpm || bpm >= thresholds.criticalHighBpm
    }

    fun isAuthoritativeDeviation(
        bpm: Int,
        thresholds: WearObservationThresholds,
    ): Boolean {
        if (!isTechnicallyValidBpm(bpm)) return false
        if (isHardCritical(bpm, thresholds)) return true
        if (bpm < thresholds.minBpm || bpm > thresholds.maxBpm) return true
        val refBase = thresholds.referenceBaselineBpm
        if (refBase != null && isTechnicallyValidBpm(refBase)) {
            if ((bpm - refBase) >= thresholds.spikeDeltaBpm) return true
        }
        return false
    }

    /**
     * Evaluates whether a batch of technically valid HR readings should trigger an immediate
     * priority transport flush instead of waiting for the next scheduled batch interval.
     * NEVER rejects or drops measurements from persistence/transport.
     */
    fun evaluatePriorityFlush(
        mode: String,
        bpm: Int,
        nowUtcMs: Long,
        lastPriorityFlushUtcMs: Long,
        thresholds: WearObservationThresholds,
        priorityFlushThrottleMs: Long = 15_000L,
    ): WearHrPriorityDecision {
        if (!isTechnicallyValidBpm(bpm)) {
            return WearHrPriorityDecision(
                isValidMeasurement = false,
                isHardCritical = false,
                isAuthoritativeDeviation = false,
                shouldPriorityFlushNow = false,
            )
        }
        val critical = isHardCritical(bpm, thresholds)
        val deviation = isAuthoritativeDeviation(bpm, thresholds)
        val normMode = mode.trim().lowercase()
        val wantsImmediate = when (normMode) {
            "workout", "recovery" -> critical
            "mode2" -> critical || deviation
            else -> critical || deviation
        }
        val throttleElapsed =
            lastPriorityFlushUtcMs == 0L || (nowUtcMs - lastPriorityFlushUtcMs) >= priorityFlushThrottleMs
        // Hard critical breaches always flush immediately if throttle elapsed (or first breach)
        return WearHrPriorityDecision(
            isValidMeasurement = true,
            isHardCritical = critical,
            isAuthoritativeDeviation = deviation,
            shouldPriorityFlushNow = wantsImmediate && throttleElapsed,
        )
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
    val extraPayload: JSONObject? = null,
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
        if (extraPayload != null) {
            put("extra_payload", extraPayload)
        }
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
                    extraPayload = obj.optJSONObject("extra_payload"),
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
    val monitoringMode: String? = null,
    val plannedCadenceSeconds: Int? = null,
    val activeSessionId: String? = null,
    val sdkCallbackAtUtcMs: Long? = null,
    val flushCycleId: String? = null,
    val medicalCycleId: String? = null,
) {
    fun toJson(
        sentAtUtcMs: Long,
        batchDeliveryMode: String? = null,
        batchId: String? = null,
    ): JSONObject = JSONObject().apply {
        put("record_id", recordId)
        put("metric_type", metricType)
        put("measured_at_utc_ms", measuredAtUtcMs)
        put(
            "delivery_mode",
            batchDeliveryMode ?: classifyDeliveryMode(measuredAtUtcMs, sentAtUtcMs),
        )
        if (!batchId.isNullOrBlank()) put("batch_id", batchId)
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
        sanitizeNullableField(commandId)?.let { put("command_id", it) }
        put("screen_interactive_at_capture", screenInteractiveAtCapture)
        put("watch_model", watchModel)
        sanitizeNullableField(monitoringMode)?.let { put("monitoring_mode", it) }
        if (plannedCadenceSeconds != null) put("planned_cadence_seconds", plannedCadenceSeconds)
        sanitizeNullableField(activeSessionId)?.let { put("active_session_id", it) }
        if (sdkCallbackAtUtcMs != null && sdkCallbackAtUtcMs > 0L) {
            put("sdk_callback_at_utc_ms", sdkCallbackAtUtcMs)
        }
        sanitizeNullableField(flushCycleId)?.let { put("flush_cycle_id", it) }
        sanitizeNullableField(medicalCycleId)?.let { put("medical_cycle_id", it) }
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

        fun classifyBatchDeliveryMode(
            records: List<WearTelemetryRecord>,
            sentAtUtcMs: Long,
            requestedMode: String = "scheduled_batch",
        ): String {
            if (records.isEmpty()) return "delayed_batch"
            val newestMs = records.maxOf { it.measuredAtUtcMs }
            val tailAgeMs = sentAtUtcMs - newestMs
            return when (requestedMode) {
                "live" -> {
                    if (tailAgeMs in -60_000L..WearTransportPaths.LIVE_FRESHNESS_MAX_AGE_MS) {
                        "live"
                    } else if (tailAgeMs in -60_000L..WearTransportPaths.SCHEDULED_BATCH_MAX_TAIL_AGE_MS) {
                        "scheduled_batch"
                    } else {
                        "delayed_batch"
                    }
                }
                "scheduled_batch" -> {
                    if (tailAgeMs in -60_000L..WearTransportPaths.SCHEDULED_BATCH_MAX_TAIL_AGE_MS) {
                        "scheduled_batch"
                    } else {
                        "delayed_batch"
                    }
                }
                else -> "delayed_batch"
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
                    commandId = obj.optNonNullString("command_id"),
                    screenInteractiveAtCapture = obj.optBoolean("screen_interactive_at_capture", false),
                    watchModel = obj.optString("watch_model", ""),
                    monitoringMode = obj.optNonNullString("monitoring_mode"),
                    plannedCadenceSeconds = if (obj.has("planned_cadence_seconds") && !obj.isNull("planned_cadence_seconds")) {
                        obj.optInt("planned_cadence_seconds")
                    } else {
                        null
                    },
                    activeSessionId = obj.optNonNullString("active_session_id"),
                    sdkCallbackAtUtcMs = if (obj.has("sdk_callback_at_utc_ms") && !obj.isNull("sdk_callback_at_utc_ms")) {
                        obj.optLong("sdk_callback_at_utc_ms")
                    } else {
                        null
                    },
                    flushCycleId = obj.optNonNullString("flush_cycle_id"),
                    medicalCycleId = obj.optNonNullString("medical_cycle_id"),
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
    REJECT_SUPERSEDED_BINDING,
}

/**
 * Pure, deterministic guard against duplicate commands, expired commands,
 * out-of-order stale sequence numbers, cross-patient command pollution,
 * and superseded delayed resets (HR-03A G-07 / §5).
 */
object WearCommandGuard {
    fun evaluate(
        command: WearCommand,
        nowUtcMs: Long,
        boundPatientHash: String?,
        lastAppliedSeq: Long,
        processedCommandIds: Set<String>,
        boundAtUtcMs: Long = 0L,
    ): CommandValidationStatus {
        if (command.commandId in processedCommandIds) {
            return CommandValidationStatus.REJECT_DUPLICATE
        }
        // HR-03A (G-07 / §5): Delayed RESET_PATIENT_BINDING stays valid past its 300s TTL for
        // the original binding when Watch reconnects offline, BUT can NEVER wipe a different
        // or newer authorized patient binding:
        // - `extraPayload.target_patient_hash` identifies the REVOKED binding (whereas `command.patientHash`
        //   carries the NEW patient hash on explicit patient switch, or "" on logout).
        // - `issuedAtUtcMs < boundAtUtcMs` rejects any delayed reset superseded by a newer authorized binding.
        if (command.commandType == WearCommandType.RESET_PATIENT_BINDING) {
            val revokedTargetHash = command.extraPayload?.optNonNullString("target_patient_hash")
            if (!boundPatientHash.isNullOrBlank() &&
                !revokedTargetHash.isNullOrBlank() &&
                revokedTargetHash != boundPatientHash
            ) {
                return CommandValidationStatus.REJECT_PATIENT_MISMATCH
            }
            if (boundAtUtcMs > 0L &&
                command.issuedAtUtcMs > 0L &&
                command.issuedAtUtcMs < boundAtUtcMs
            ) {
                return CommandValidationStatus.REJECT_SUPERSEDED_BINDING
            }
            return CommandValidationStatus.ACCEPT
        }
        if (nowUtcMs > command.expiresAtUtcMs) {
            return CommandValidationStatus.REJECT_EXPIRED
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

    fun cancelPendingHrResume() {
        shouldResumeHrAfterSpO2 = false
    }

    fun reset() {
        shouldResumeHrAfterSpO2 = false
        activeSpO2CommandId = null
    }
}

/**
 * HR-03: Ephemeral UI-only Live BPM payload sent Watch -> Phone over `MessageClient`
 * (`/aegis/s4b/live_bpm`) strictly while the Workout Monitoring screen is actively open.
 *
 * NEVER written to SQLite upload queues, NEVER mirrored to DataClient, and NEVER posted to Backend.
 */
data class WearLiveBpmPayload(
    val patientHash: String,
    val bpm: Int?,
    val measuredAtUtcMs: Long?,
    val valid: Boolean,
    val statusCode: Int,
    val activeSessionId: String?,
    val watchScreenInteractive: Boolean,
    val emittedAtUtcMs: Long,
    val reason: String? = null,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("schema_version", WearTransportPaths.SCHEMA_VERSION)
        put("patient_hash", patientHash)
        if (bpm != null) put("bpm", bpm)
        if (measuredAtUtcMs != null) put("measured_at_utc_ms", measuredAtUtcMs)
        put("valid", valid)
        put("status_code", statusCode)
        sanitizeNullableField(activeSessionId)?.let { put("active_session_id", it) }
        put("watch_screen_interactive", watchScreenInteractive)
        put("emitted_at_utc_ms", emittedAtUtcMs)
        sanitizeNullableField(reason)?.let { put("reason", it) }
    }

    companion object {
        fun fromJson(raw: String): WearLiveBpmPayload? = try {
            val obj = JSONObject(raw)
            WearLiveBpmPayload(
                patientHash = obj.optNonNullString("patient_hash").orEmpty(),
                bpm = if (obj.has("bpm") && !obj.isNull("bpm")) obj.optInt("bpm") else null,
                measuredAtUtcMs = if (obj.has("measured_at_utc_ms") && !obj.isNull("measured_at_utc_ms")) {
                    obj.optLong("measured_at_utc_ms")
                } else {
                    null
                },
                valid = obj.optBoolean("valid", false),
                statusCode = obj.optInt("status_code", 0),
                activeSessionId = obj.optNonNullString("active_session_id"),
                watchScreenInteractive = obj.optBoolean("watch_screen_interactive", false),
                emittedAtUtcMs = obj.optLong("emitted_at_utc_ms", 0L),
                reason = obj.optNonNullString("reason"),
            )
        } catch (_: Throwable) {
            null
        }
    }
}
