package com.hai.aegis.samsungdata

import java.security.MessageDigest

/**
 * HR-04 Phase 2 — Strictly Debug-Only Samsung Health Data SDK 1.1.0 Pilot Policy & Virtual Metric Shelves.
 *
 * Pure Kotlin (no Android framework dependencies) so every policy invariant is directly covered by
 * JVM unit tests in `src/testDebug`.
 *
 * Invariants:
 * - READ-ONLY: zero write/insert/update/delete operations.
 * - Strict 13-DataType allowlist covering all 15 Owner-approved categories.
 * - Strict denylist excluding GPS routes, HR (Sensor SDK owns HR-01..HR-03A), BP, ECG,
 *   Sleep Apnea, IHRN, User Profile, and Goal types.
 * - Preserves Phase 3 Virtual Metric Shelves contract (canonical metric, unit, aggregation semantics,
 *   external_record_id prefix, source/provenance, missing-vs-zero semantics).
 */
object SamsungHealthDataPilotConfig {
    const val SDK_VERSION_EXPECTED = "1.1.0"
    const val MIN_ANDROID_SDK_INT = 29
    const val MIN_SAMSUNG_HEALTH_VERSION = "6.30.2"
    const val SAMSUNG_HEALTH_PACKAGE = "com.sec.android.app.shealth"
    const val TRANSPORT_ORIGIN = "samsung_health_data_sdk"
    const val DEFAULT_LOOKBACK_DAYS = 7
    const val TARGET_PRODUCTION_SYNC_INTERVAL_MINUTES = 60

    enum class MetricDiagnosticStatus {
        OK,
        EMPTY,
        PERMISSION_DENIED,
        UNSUPPORTED,
        ERROR,
    }

    enum class AggregationSemantics(val wireName: String) {
        INSTANTANEOUS("instantaneous"),
        INTERVAL("interval"),
        CUMULATIVE("cumulative"),
        SESSION("session"),
        DAILY_SCORE("daily_score"),
    }

    data class VirtualMetricShelfSpec(
        val dataTypeKey: String,
        val canonicalMetric: String,
        val units: List<String>,
        val aggregationSemantics: AggregationSemantics,
        val externalIdPrefix: String,
        val isAggregateOnly: Boolean,
        val supportsReadChanges: Boolean,
        val supportsAssociates: Boolean,
        val officialFields: List<String>,
        val aggregateOperations: List<String>,
        val notes: String = "",
    )

    /**
     * Exact 13 allowed DataTypes (verified against samsung-health-data-api-1.1.0.aar bytecode).
     */
    val ALLOWED_SHELVES: List<VirtualMetricShelfSpec> = listOf(
        VirtualMetricShelfSpec(
            dataTypeKey = "SLEEP",
            canonicalMetric = "sleep_session",
            units = listOf("minutes", "score_0_100"),
            aggregationSemantics = AggregationSemantics.SESSION,
            externalIdPrefix = "shds:sleep:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = true,
            officialFields = listOf("DURATION", "SESSIONS", "SLEEP_SCORE"),
            aggregateOperations = listOf("TOTAL_DURATION"),
            notes = "Associates: SKIN_TEMPERATURE, BLOOD_OXYGEN; StageType: UNDEFINED, AWAKE, LIGHT, DEEP, REM",
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "ENERGY_SCORE",
            canonicalMetric = "energy_score",
            units = listOf("score_0_100"),
            aggregationSemantics = AggregationSemantics.DAILY_SCORE,
            externalIdPrefix = "shds:energy_score:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = false,
            officialFields = listOf("ENERGY_SCORE"),
            aggregateOperations = emptyList(),
            notes = "Read-only; uses LocalDateBuilder (LocalDateFilter)",
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "STEPS",
            canonicalMetric = "steps",
            units = listOf("count"),
            aggregationSemantics = AggregationSemantics.INTERVAL,
            externalIdPrefix = "shds:steps:",
            isAggregateOnly = true,
            supportsReadChanges = false,
            supportsAssociates = false,
            officialFields = emptyList(),
            aggregateOperations = listOf("TOTAL"),
            notes = "Aggregate-only; supports LocalTimeGroup HOURLY & DAILY",
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "ACTIVITY_SUMMARY",
            canonicalMetric = "activity_summary",
            units = listOf("kcal", "m", "seconds"),
            aggregationSemantics = AggregationSemantics.INTERVAL,
            externalIdPrefix = "shds:activity_summary:",
            isAggregateOnly = true,
            supportsReadChanges = false,
            supportsAssociates = false,
            officialFields = emptyList(),
            aggregateOperations = listOf(
                "TOTAL_ACTIVE_CALORIES_BURNED",
                "TOTAL_CALORIES_BURNED",
                "TOTAL_ACTIVE_TIME",
                "TOTAL_DISTANCE",
            ),
            notes = "Aggregate-only; supports LocalTimeGroup HOURLY & DAILY; avoids double-counting phone+watch",
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "FLOORS_CLIMBED",
            canonicalMetric = "floors_climbed",
            units = listOf("floors"),
            aggregationSemantics = AggregationSemantics.INTERVAL,
            externalIdPrefix = "shds:floors:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = false,
            officialFields = listOf("FLOOR"),
            aggregateOperations = listOf("TOTAL"),
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "EXERCISE",
            canonicalMetric = "exercise_session",
            units = listOf("minutes", "kcal", "m", "bpm", "ml_kg_min"),
            aggregationSemantics = AggregationSemantics.SESSION,
            externalIdPrefix = "shds:exercise:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = false,
            officialFields = listOf("EXERCISE_TYPE", "CUSTOM_TITLE", "SESSIONS"),
            aggregateOperations = listOf("TOTAL_CALORIES", "TOTAL_DURATION"),
            notes = "ExerciseSession includes vo2Max, calories, distance, HR/speed/cadence/altitude/power/log; GPS route strictly ignored",
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "BODY_COMPOSITION",
            canonicalMetric = "body_composition",
            units = listOf("kg", "cm", "percent", "kg_m2", "L", "kcal_day"),
            aggregationSemantics = AggregationSemantics.INSTANTANEOUS,
            externalIdPrefix = "shds:body_comp:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = false,
            officialFields = listOf(
                "WEIGHT",
                "HEIGHT",
                "BODY_FAT",
                "SKELETAL_MUSCLE",
                "MUSCLE_MASS",
                "BASAL_METABOLIC_RATE",
                "BODY_FAT_MASS",
                "FAT_FREE_MASS",
                "FAT_FREE",
                "SKELETAL_MUSCLE_MASS",
                "TOTAL_BODY_WATER",
                "BODY_MASS_INDEX",
            ),
            aggregateOperations = emptyList(),
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "NUTRITION",
            canonicalMetric = "nutrition_intake",
            units = listOf("kcal", "g", "mg", "percent_dv"),
            aggregationSemantics = AggregationSemantics.SESSION,
            externalIdPrefix = "shds:nutrition:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = false,
            officialFields = listOf(
                "MEAL_TYPE",
                "CALORIES",
                "TITLE",
                "TOTAL_FAT",
                "SATURATED_FAT",
                "POLYSATURATED_FAT",
                "MONOSATURATED_FAT",
                "TRANS_FAT",
                "CARBOHYDRATE",
                "DIETARY_FIBER",
                "SUGAR",
                "PROTEIN",
                "CHOLESTEROL",
                "SODIUM",
                "POTASSIUM",
                "VITAMIN_A",
                "VITAMIN_C",
                "CALCIUM",
                "IRON",
            ),
            aggregateOperations = listOf("TOTAL_CALORIES"),
            notes = "TITLE redacted in diagnostic logs; missing micronutrients remain null (not 0)",
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "WATER_INTAKE",
            canonicalMetric = "water_intake",
            units = listOf("ml"),
            aggregationSemantics = AggregationSemantics.INTERVAL,
            externalIdPrefix = "shds:water:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = false,
            officialFields = listOf("AMOUNT"),
            aggregateOperations = listOf("TOTAL"),
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "SKIN_TEMPERATURE",
            canonicalMetric = "skin_temperature",
            units = listOf("celsius"),
            aggregationSemantics = AggregationSemantics.INTERVAL,
            externalIdPrefix = "shds:skin_temp:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = false,
            officialFields = listOf(
                "SKIN_TEMPERATURE",
                "MIN_SKIN_TEMPERATURE",
                "MAX_SKIN_TEMPERATURE",
                "SERIES_DATA",
            ),
            aggregateOperations = emptyList(),
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "BODY_TEMPERATURE",
            canonicalMetric = "body_temperature",
            units = listOf("celsius"),
            aggregationSemantics = AggregationSemantics.INSTANTANEOUS,
            externalIdPrefix = "shds:body_temp:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = false,
            officialFields = listOf("BODY_TEMPERATURE"),
            aggregateOperations = emptyList(),
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "BLOOD_OXYGEN",
            canonicalMetric = "nocturnal_spo2",
            units = listOf("percent"),
            aggregationSemantics = AggregationSemantics.INTERVAL,
            externalIdPrefix = "shds:spo2:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = false,
            officialFields = listOf(
                "OXYGEN_SATURATION",
                "MIN_OXYGEN_SATURATION",
                "MAX_OXYGEN_SATURATION",
                "SERIES_DATA",
            ),
            aggregateOperations = emptyList(),
            notes = "Accumulated/nocturnal SpO2 only; NEVER substitutes live Mode 2 SPO2_ON_DEMAND",
        ),
        VirtualMetricShelfSpec(
            dataTypeKey = "BLOOD_GLUCOSE",
            canonicalMetric = "blood_glucose",
            units = listOf("mmol_l"),
            aggregationSemantics = AggregationSemantics.INSTANTANEOUS,
            externalIdPrefix = "shds:glucose:",
            isAggregateOnly = false,
            supportsReadChanges = true,
            supportsAssociates = false,
            officialFields = listOf(
                "GLUCOSE_LEVEL",
                "SERIES_DATA",
                "MEASUREMENT_TYPE",
                "SAMPLE_SOURCE_TYPE",
                "MEAL_TIME",
                "MEAL_STATUS",
                "INSULIN_INJECTED",
                "MEDICATION_TAKEN",
            ),
            aggregateOperations = emptyList(),
        ),
    )

    val ALLOWED_DATA_TYPE_KEYS: Set<String> = ALLOWED_SHELVES.map { it.dataTypeKey }.toSet()

    /**
     * Explicitly forbidden DataTypes that MUST NEVER be requested or read by HR-04.
     */
    val DENIED_DATA_TYPE_KEYS: Set<String> = setOf(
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

    fun shelfByKey(key: String): VirtualMetricShelfSpec? =
        ALLOWED_SHELVES.firstOrNull { it.dataTypeKey == key }

    fun classifyMetricStatus(
        supported: Boolean,
        permissionGranted: Boolean,
        hasError: Boolean,
        recordCount: Int,
    ): MetricDiagnosticStatus {
        if (!supported) return MetricDiagnosticStatus.UNSUPPORTED
        if (!permissionGranted) return MetricDiagnosticStatus.PERMISSION_DENIED
        if (hasError) return MetricDiagnosticStatus.ERROR
        return if (recordCount > 0) MetricDiagnosticStatus.OK else MetricDiagnosticStatus.EMPTY
    }

    /**
     * Parses a dotted version string like "6.30.2.005" and checks if it meets `minVersion` ("6.30.2").
     */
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
     * Requirement #8: Cursor MUST advance strictly after server-confirmed delivery.
     * On delivery failure or empty/stale candidate, previous cursor is preserved for safe re-read
     * directly from Samsung Health.
     */
    data class CursorAdvanceResult(
        val nextCursorUtcMs: Long?,
        val advanced: Boolean,
    )

    fun evaluateCursorAdvance(
        previousCursorUtcMs: Long?,
        candidateCursorUtcMs: Long?,
        serverDeliveryConfirmed: Boolean,
    ): CursorAdvanceResult {
        if (!serverDeliveryConfirmed || candidateCursorUtcMs == null) {
            return CursorAdvanceResult(nextCursorUtcMs = previousCursorUtcMs, advanced = false)
        }
        if (previousCursorUtcMs != null && candidateCursorUtcMs <= previousCursorUtcMs) {
            return CursorAdvanceResult(nextCursorUtcMs = previousCursorUtcMs, advanced = false)
        }
        return CursorAdvanceResult(nextCursorUtcMs = candidateCursorUtcMs, advanced = true)
    }

    /**
     * Phase 3 aggregate-only dedup helper: compares current hourly buckets against last server-confirmed
     * bucket fingerprints to identify strictly new vs updated (requiring /sync-reconcile) buckets.
     */
    data class AggregateBucketUpdate(
        val bucketKey: String,
        val fingerprint: String,
        val requiresReconcile: Boolean,
    )

    fun diffAggregateBuckets(
        lastConfirmedFingerprints: Map<String, String>,
        currentBuckets: Map<String, String>,
    ): List<AggregateBucketUpdate> {
        val updates = mutableListOf<AggregateBucketUpdate>()
        for ((bucketKey, currentFp) in currentBuckets) {
            val prevFp = lastConfirmedFingerprints[bucketKey]
            when {
                prevFp == null -> updates.add(
                    AggregateBucketUpdate(
                        bucketKey = bucketKey,
                        fingerprint = currentFp,
                        requiresReconcile = false,
                    ),
                )
                prevFp != currentFp -> updates.add(
                    AggregateBucketUpdate(
                        bucketKey = bucketKey,
                        fingerprint = currentFp,
                        requiresReconcile = true,
                    ),
                )
            }
        }
        return updates
    }

    /**
     * One-way truncated SHA-256 hash so diagnostic reports never expose raw UIDs or device IDs in plaintext.
     */
    fun hashIdentifier(raw: String?): String? {
        if (raw.isNullOrBlank()) return null
        val digest = MessageDigest.getInstance("SHA-256").digest(raw.toByteArray(Charsets.UTF_8))
        return digest.take(8).joinToString("") { "%02x".format(it) }
    }

    /**
     * Redacts free-text user-entered labels (Nutrition TITLE, Exercise CUSTOM_TITLE/comment)
     * to a boolean presence marker so diagnostic summaries carry zero user free-text PHI.
     */
    fun redactFreeTextToPresence(raw: String?): String =
        if (raw.isNullOrBlank()) "absent" else "present(len=${raw.length})"
}
