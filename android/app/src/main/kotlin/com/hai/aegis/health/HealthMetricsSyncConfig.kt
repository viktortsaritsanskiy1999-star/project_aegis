package com.hai.aegis.health

import java.security.MessageDigest

/**
 * HR-04 Phase 3 — Pure Kotlin Production Sync Policy, Virtual Metric Shelves & Source-Routing Rules.
 *
 * Strictly zero Android framework dependencies so every production invariant is covered directly
 * by JVM unit tests in `src/test`.
 */
object HealthMetricsSyncConfig {
    const val TARGET_PERIODIC_INTERVAL_MINUTES = 60L
    const val MIN_PERIODIC_INTERVAL_MINUTES = 15L
    const val MIN_ANDROID_SDK_INT_FOR_DATA_SDK = 29
    const val MIN_SAMSUNG_HEALTH_VERSION = "6.30.2"
    const val SAMSUNG_HEALTH_PACKAGE = "com.sec.android.app.shealth"
    const val PHONE_TRACKER_HC_ORIGIN_PREFIX = "com.android.healthconnect.phone"

    const val TRANSPORT_ORIGIN_DATA_SDK = "samsung_health_data_sdk"
    const val TRANSPORT_ORIGIN_HEALTH_CONNECT = "health_connect"

    const val MAX_CURSOR_AGE_MS = 7L * 24L * 60L * 60L * 1000L // 7 days expired-cursor recovery cap
    const val BOOTSTRAP_LOOKBACK_DAYS = 7L
    const val AGGREGATE_ROLLING_LOOKBACK_HOURS = 48L
    const val BUCKET_FINGERPRINT_RETENTION_HOURS = 72L
    const val MAX_HTTP_CHUNK_ITEMS = 150

    /**
     * Exact 13 approved Samsung Health Data SDK DataType keys (strictly READ-ONLY).
     */
    val APPROVED_DATA_SDK_KEYS: Set<String> = linkedSetOf(
        "SLEEP",
        "ENERGY_SCORE",
        "STEPS",
        "ACTIVITY_SUMMARY",
        "FLOORS_CLIMBED",
        "EXERCISE",
        "BODY_COMPOSITION",
        "NUTRITION",
        "WATER_INTAKE",
        "SKIN_TEMPERATURE",
        "BODY_TEMPERATURE",
        "BLOOD_OXYGEN",
        "BLOOD_GLUCOSE",
    )

    /**
     * Explicitly forbidden DataTypes that MUST NEVER be requested or read.
     */
    val DENIED_DATA_SDK_KEYS: Set<String> = setOf(
        "EXERCISE_LOCATION",
        "HEART_RATE",
        "BLOOD_PRESSURE",
        "SLEEP_APNEA",
        "IRREGULAR_HEART_RHYTHM_NOTIFICATION",
        "USER_PROFILE",
        "SLEEP_GOAL",
        "STEPS_GOAL",
        "ACTIVE_CALORIES_BURNED_GOAL",
        "ACTIVE_TIME_GOAL",
        "WATER_INTAKE_GOAL",
        "NUTRITION_GOAL",
    )

    /**
     * Health Connect metric keys suppressed across ALL origins (including `com.android.healthconnect.phone.*`
     * and `com.sec.android.app.shealth`) when Samsung Health Data SDK owns the corresponding fused activity group.
     */
    private val HC_ACTIVITY_FUSED_MAP: Map<String, Set<String>> = mapOf(
        "STEPS" to setOf("steps"),
        "ACTIVITY_SUMMARY" to setOf("active_calories", "total_calories", "distance"),
        "FLOORS_CLIMBED" to setOf("floors_climbed"),
    )

    /**
     * Health Connect metric keys suppressed strictly for `com.sec.android.app.shealth` origin
     * when Samsung Health Data SDK owns that metric (preserving independent third-party HC devices
     * such as smart scales).
     */
    private val HC_SAMSUNG_ORIGIN_OVERLAP_MAP: Map<String, Set<String>> = mapOf(
        "SLEEP" to setOf("sleep"),
        "EXERCISE" to setOf("exercise"),
        "BLOOD_OXYGEN" to setOf("oxygen_saturation"),
        "SKIN_TEMPERATURE" to setOf("skin_temperature"),
        "BODY_TEMPERATURE" to setOf("body_temperature"),
        "BODY_COMPOSITION" to setOf(
            "weight",
            "height",
            "body_fat",
            "lean_body_mass",
            "body_water_mass",
            "basal_metabolic_rate",
        ),
        "NUTRITION" to setOf("nutrition"),
        "WATER_INTAKE" to setOf("hydration"),
        "BLOOD_GLUCOSE" to setOf("blood_glucose"),
    )

    data class HealthConnectSuppressionPlan(
        /** HC metric keys to suppress completely (all origins, preventing phone-tracker double-count). */
        val suppressAllOriginsMetricKeys: Set<String>,
        /** HC metric keys to suppress only when `dataOrigin == com.sec.android.app.shealth`. */
        val suppressSamsungOriginMetricKeys: Set<String>,
    ) {
        fun shouldSuppressHealthConnectRecord(metricKey: String, dataOrigin: String): Boolean {
            if (metricKey in suppressAllOriginsMetricKeys) return true
            if (metricKey in suppressSamsungOriginMetricKeys) {
                val cleanOrigin = dataOrigin.trim().lowercase()
                if (cleanOrigin == SAMSUNG_HEALTH_PACKAGE) return true
            }
            return false
        }
    }

    /**
     * Computes deterministic Health Connect suppression rules from the set of Samsung Health Data SDK
     * metric keys that ACTUALLY succeeded in the current sync pass.
     *
     * If Data SDK hit 2003 (ERR_ACCESS_CONTROL), was unavailable, or lacked permission for a metric,
     * that key is NOT in `activeDataSdkKeys` -> Health Connect automatically serves as fallback with
     * zero suppression for that metric!
     */
    fun buildHealthConnectSuppressionPlan(activeDataSdkKeys: Set<String>): HealthConnectSuppressionPlan {
        val suppressAll = linkedSetOf<String>()
        val suppressSamsung = linkedSetOf<String>()
        for (sdkKey in activeDataSdkKeys) {
            HC_ACTIVITY_FUSED_MAP[sdkKey]?.let { suppressAll.addAll(it) }
            HC_SAMSUNG_ORIGIN_OVERLAP_MAP[sdkKey]?.let { suppressSamsung.addAll(it) }
        }
        return HealthConnectSuppressionPlan(
            suppressAllOriginsMetricKeys = suppressAll,
            suppressSamsungOriginMetricKeys = suppressSamsung,
        )
    }

    /**
     * Physical P-3 fix: When previously suppressed Health Connect metric groups become unsuppressed
     * (e.g., Data SDK switches from active -> 2003 ERR_ACCESS_CONTROL or loses permission), the
     * prior `hcChangesToken` was fast-forwarded past those suppressed records. Returning `true`
     * forces a bounded 48h Health Connect fallback backfill so zero records are missed on switch.
     */
    fun shouldResetHcTokenForFallback(
        previousSuppressedKeys: Set<String>,
        currentSuppressedKeys: Set<String>,
    ): Boolean = previousSuppressedKeys.any { it !in currentSuppressedKeys }

    /**
     * Physical P-3 fix: Samsung Health writes ongoing day/hour interval buckets (e.g. today's
     * Health Connect StepsRecord ending at 23:59:59.999 local time, or the current open hour)
     * whose `endEpochMs` lies in the future relative to `nowEpochMs`. Clamping `measured_at` to
     * `nowEpochMs` (while preserving exact `window_start`/`window_end` metadata) prevents Backend
     * HTTP 422 future-timestamp rejection without altering completed historical intervals.
     */
    fun clampOngoingIntervalMeasuredAt(
        startEpochMs: Long,
        endEpochMs: Long,
        nowEpochMs: Long,
    ): Long {
        return if (startEpochMs <= nowEpochMs && endEpochMs > nowEpochMs) {
            nowEpochMs
        } else {
            endEpochMs
        }
    }

    /**
     * Carbon High MEDIUM-1 fix: strictly filters Sleep.Associates to only those types whose
     * READ permissions were actually granted by the user.
     */
    fun selectGrantedSleepAssociates(grantedDataSdkKeys: Set<String>): Set<String> {
        val out = linkedSetOf<String>()
        if ("BLOOD_OXYGEN" in grantedDataSdkKeys) out.add("BLOOD_OXYGEN")
        if ("SKIN_TEMPERATURE" in grantedDataSdkKeys) out.add("SKIN_TEMPERATURE")
        return out
    }

    fun isVersionAtLeast(actualVersion: String?, minVersion: String = MIN_SAMSUNG_HEALTH_VERSION): Boolean {
        if (actualVersion.isNullOrBlank()) return false
        val actualParts = actualVersion.trim().split(".").map {
            it.takeWhile { ch -> ch.isDigit() }.toIntOrNull() ?: 0
        }
        val minParts = minVersion.trim().split(".").map {
            it.takeWhile { ch -> ch.isDigit() }.toIntOrNull() ?: 0
        }
        val maxLen = maxOf(actualParts.size, minParts.size)
        for (i in 0 until maxLen) {
            val a = actualParts.getOrElse(i) { 0 }
            val m = minParts.getOrElse(i) { 0 }
            if (a != m) return a > m
        }
        return true
    }

    /**
     * Determines whether a stored per-metric `readChanges()` cursor is still valid or expired/missing
     * (requiring a bounded 7-day fallback read).
     */
    fun isCursorExpiredOrMissing(cursorUtcMs: Long?, nowUtcMs: Long): Boolean {
        if (cursorUtcMs == null || cursorUtcMs <= 0L) return true
        if (cursorUtcMs > nowUtcMs + 60_000L) return true
        return (nowUtcMs - cursorUtcMs) > MAX_CURSOR_AGE_MS
    }

    /**
     * Strictly advances cursor ONLY after server HTTP 2xx confirmation.
     */
    fun nextCommittedCursor(
        previousCursorUtcMs: Long?,
        candidateCursorUtcMs: Long?,
        deliveryConfirmed: Boolean,
    ): Long? {
        if (!deliveryConfirmed || candidateCursorUtcMs == null) return previousCursorUtcMs
        if (previousCursorUtcMs != null && candidateCursorUtcMs <= previousCursorUtcMs) {
            return previousCursorUtcMs
        }
        return candidateCursorUtcMs
    }

    /**
     * NEO cycle temporal boundary enforcement on Phone before upload:
     * drops non-historical records whose timestamp predates or equals `cycleFloorUtcMs`.
     */
    fun passesCycleFloor(measuredAtUtcMs: Long, cycleFloorUtcMs: Long?): Boolean {
        if (cycleFloorUtcMs == null || cycleFloorUtcMs <= 0L) return true
        return measuredAtUtcMs > cycleFloorUtcMs
    }

    /**
     * Compares current hourly aggregate buckets against last server-confirmed fingerprints.
     * Returns only brand-new or value-changed buckets (preventing redundant uploads & double-counting).
     */
    data class BucketDelta(
        val bucketKey: String,
        val fingerprint: String,
        val isUpdate: Boolean,
    )

    fun diffHourlyBuckets(
        lastConfirmedFingerprints: Map<String, String>,
        currentFingerprints: Map<String, String>,
    ): List<BucketDelta> {
        val deltas = mutableListOf<BucketDelta>()
        for ((k, fp) in currentFingerprints) {
            val prev = lastConfirmedFingerprints[k]
            when {
                prev == null -> deltas.add(BucketDelta(k, fp, isUpdate = false))
                prev != fp -> deltas.add(BucketDelta(k, fp, isUpdate = true))
            }
        }
        return deltas
    }

    /**
     * Deterministic idempotency key incorporating cycleId, externalRecordId, and version token
     * (updateTime or value fingerprint) so unchanged retries deduplicate cleanly while updated
     * values get a fresh key and atomically replace the prior row on Backend.
     */
    fun buildIdempotencyKey(cycleId: String, externalRecordId: String, versionToken: String): String {
        val raw = "$cycleId|$externalRecordId|$versionToken"
        val digest = MessageDigest.getInstance("SHA-256")
            .digest(raw.toByteArray(Charsets.UTF_8))
            .take(12)
            .joinToString("") { "%02x".format(it) }
        return "idem_${cycleId}_hr04_$digest"
    }
}
