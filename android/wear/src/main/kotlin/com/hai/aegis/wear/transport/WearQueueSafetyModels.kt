package com.hai.aegis.wear.transport

import org.json.JSONObject

/**
 * Explicit monitoring degradation & data-gap metadata recorded whenever physical queue storage
 * is exhausted (never silent eviction). Propagated Watch -> Phone -> Backend -> Flutter so an
 * incomplete monitoring period is never represented as fully observed.
 */
data class WearQueueDegradationState(
    val monitoringDegraded: Boolean = false,
    val unreportedOverflowCount: Long = 0L,
    val totalOverflowCount: Long = 0L,
    val gapFromUtcMs: Long? = null,
    val gapToUtcMs: Long? = null,
    val reason: String? = null,
    val source: String = "watch_queue",
) {
    fun hasUnreportedGap(): Boolean = unreportedOverflowCount > 0L

    fun toJson(): JSONObject = JSONObject().apply {
        put("monitoring_degraded", monitoringDegraded || unreportedOverflowCount > 0L || totalOverflowCount > 0L)
        put("source", source)
        put("overflow_count", unreportedOverflowCount)
        put("total_overflow_count", totalOverflowCount)
        if (gapFromUtcMs != null && gapFromUtcMs > 0L) put("gap_from_utc_ms", gapFromUtcMs)
        if (gapToUtcMs != null && gapToUtcMs > 0L) put("gap_to_utc_ms", gapToUtcMs)
        sanitizeNullableField(reason)?.let { put("reason", it) }
    }

    companion object {
        fun fromJson(obj: JSONObject?): WearQueueDegradationState {
            if (obj == null) return WearQueueDegradationState()
            val unreported = obj.optLong("overflow_count", 0L).coerceAtLeast(0L)
            val total = obj.optLong("total_overflow_count", unreported).coerceAtLeast(unreported)
            val fromMs = if (obj.has("gap_from_utc_ms") && !obj.isNull("gap_from_utc_ms")) {
                obj.optLong("gap_from_utc_ms", 0L).takeIf { it > 0L }
            } else {
                null
            }
            val toMs = if (obj.has("gap_to_utc_ms") && !obj.isNull("gap_to_utc_ms")) {
                obj.optLong("gap_to_utc_ms", 0L).takeIf { it > 0L }
            } else {
                null
            }
            val degraded = obj.optBoolean("monitoring_degraded", total > 0L)
            return WearQueueDegradationState(
                monitoringDegraded = degraded || total > 0L,
                unreportedOverflowCount = unreported,
                totalOverflowCount = total,
                gapFromUtcMs = fromMs,
                gapToUtcMs = toMs,
                reason = obj.optNonNullString("reason"),
                source = obj.optNonNullString("source") ?: "watch_queue",
            )
        }
    }
}

/**
 * Aggregated Watch telemetry pipeline counters (Task 4).
 * Emitted once per flush / batch rather than logging per individual measurement.
 */
data class WearPipelineCounters(
    val sdkRawCount: Long = 0L,
    val sdkInvalidCount: Long = 0L,
    val sdkValidCount: Long = 0L,
    val queuedCount: Long = 0L,
    val sentCount: Long = 0L,
    val acknowledgedCount: Long = 0L,
    val overflowCount: Long = 0L,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("sdk_raw_count", sdkRawCount)
        put("sdk_invalid_count", sdkInvalidCount)
        put("sdk_valid_count", sdkValidCount)
        put("queued", queuedCount)
        put("sent", sentCount)
        put("acknowledged", acknowledgedCount)
        put("overflow", overflowCount)
    }

    companion object {
        fun fromJson(obj: JSONObject?): WearPipelineCounters {
            if (obj == null) return WearPipelineCounters()
            return WearPipelineCounters(
                sdkRawCount = obj.optLong("sdk_raw_count", 0L).coerceAtLeast(0L),
                sdkInvalidCount = obj.optLong("sdk_invalid_count", 0L).coerceAtLeast(0L),
                sdkValidCount = obj.optLong("sdk_valid_count", 0L).coerceAtLeast(0L),
                queuedCount = obj.optLong("queued", 0L).coerceAtLeast(0L),
                sentCount = obj.optLong("sent", 0L).coerceAtLeast(0L),
                acknowledgedCount = obj.optLong("acknowledged", 0L).coerceAtLeast(0L),
                overflowCount = obj.optLong("overflow", 0L).coerceAtLeast(0L),
            )
        }
    }
}

/**
 * Outcome of an explicit, non-silent bounded capacity enforcement pass when physical storage
 * limits are reached.
 */
data class ExplicitEvictionOutcome<T>(
    val retained: List<T>,
    val evicted: List<T>,
    val updatedDegradation: WearQueueDegradationState,
)

/**
 * Pure, deterministic queue overflow safety policy:
 * - Under normal operation (`items.size <= maxUnacknowledged`), NEVER drops any record.
 * - ONLY when physical capacity ([maxUnacknowledged]) is exhausted does it evict oldest
 *   non-critical `heart_rate` records first (preserving SpO2 and critical HR boundaries),
 *   while ALWAYS recording exact `overflow_count`, `[gap_from_utc_ms, gap_to_utc_ms]`,
 *   `reason`, and `monitoring_degraded = true`.
 */
object WearSafeQueueOverflowPolicy {
    /**
     * Compact SQLite target on Galaxy Watch:
     * 86,400 unacknowledged records = 24 full hours of continuous 1-Hz HR (~13-14 MB in SQLite).
     */
    const val WATCH_COMPACT_SQLITE_CAPACITY_RECORDS = 86_400

    /**
     * Minimum free disk headroom required before triggering explicit physical storage degradation.
     */
    const val WATCH_MIN_FREE_DISK_BYTES = 32L * 1024L * 1024L

    fun recordExplicitLoss(
        current: WearQueueDegradationState,
        lostTimestampsUtcMs: List<Long>,
        lostCountOverride: Long? = null,
        reason: String,
        source: String = current.source,
    ): WearQueueDegradationState {
        val count = (lostCountOverride ?: lostTimestampsUtcMs.size.toLong()).coerceAtLeast(0L)
        if (count <= 0L) return current
        val validTs = lostTimestampsUtcMs.filter { it > 0L }
        val minNew = validTs.minOrNull()
        val maxNew = validTs.maxOrNull()
        val mergedFrom = listOfNotNull(current.gapFromUtcMs, minNew).minOrNull()
        val mergedTo = listOfNotNull(current.gapToUtcMs, maxNew).maxOrNull()
        return current.copy(
            monitoringDegraded = true,
            unreportedOverflowCount = current.unreportedOverflowCount + count,
            totalOverflowCount = current.totalOverflowCount + count,
            gapFromUtcMs = mergedFrom,
            gapToUtcMs = mergedTo,
            reason = reason,
            source = source,
        )
    }

    fun enforceCapacityExplicitly(
        records: List<WearTelemetryRecord>,
        maxUnacknowledged: Int,
        currentDegradation: WearQueueDegradationState,
        thresholds: WearObservationThresholds = WearObservationThresholds(),
        reason: String = "watch_queue_capacity_exhausted",
    ): ExplicitEvictionOutcome<WearTelemetryRecord> {
        if (maxUnacknowledged <= 0 || records.size <= maxUnacknowledged) {
            return ExplicitEvictionOutcome(
                retained = records,
                evicted = emptyList(),
                updatedDegradation = currentDegradation,
            )
        }
        val mutable = records.toMutableList()
        val evicted = mutableListOf<WearTelemetryRecord>()
        while (mutable.size > maxUnacknowledged) {
            // Priority order on physical exhaustion:
            // 1) oldest non-critical heart_rate
            // 2) oldest heart_rate (even critical if entire queue is critical)
            // 3) oldest remaining record (SpO2)
            val idxNonCritHr = mutable.indexOfFirst { rec ->
                rec.metricType == "heart_rate" &&
                    (rec.pulseBpm == null || !WearAnomalyObservationGuard.isHardCritical(rec.pulseBpm, thresholds))
            }
            val evictIdx = when {
                idxNonCritHr >= 0 -> idxNonCritHr
                else -> mutable.indexOfFirst { it.metricType == "heart_rate" }.takeIf { it >= 0 } ?: 0
            }
            evicted.add(mutable.removeAt(evictIdx))
        }
        val updated = recordExplicitLoss(
            current = currentDegradation,
            lostTimestampsUtcMs = evicted.map { it.measuredAtUtcMs },
            reason = reason,
            source = "watch_queue",
        )
        return ExplicitEvictionOutcome(
            retained = mutable,
            evicted = evicted,
            updatedDegradation = updated,
        )
    }
}
