package com.hai.aegis.wear.ui

import com.hai.aegis.wear.transport.WearTransportPaths
import com.hai.aegis.wear.transport.sanitizeNullableField
import kotlin.math.roundToInt

enum class WearUiMetricType(val wireName: String) {
    HEART_RATE("heart_rate"),
    SPO2("spo2");

    companion object {
        fun fromWire(raw: String?): WearUiMetricType? = when (raw?.trim()?.lowercase()) {
            "heart_rate" -> HEART_RATE
            "spo2" -> SPO2
            else -> null
        }
    }
}

data class WearUiMetricSample(
    val metricType: WearUiMetricType,
    val measuredAtUtcMs: Long,
    val value: Int,
    val patientHash: String,
    val cycleId: String? = null,
    val sessionId: String? = null,
)

data class LastHourSummarySnapshot(
    val medianHrBpm: Int? = null,
    val minHrBpm: Int? = null,
    val maxHrBpm: Int? = null,
    val latestSpo2Percent: Int? = null,
    val latestSpo2MeasuredAtUtcMs: Long? = null,
    val hrSampleCount: Int = 0,
) {
    val hasHeartRateData: Boolean get() = hrSampleCount > 0 && medianHrBpm != null
    val hasSpO2Data: Boolean get() = latestSpo2Percent != null
}

/**
 * Dedicated statistics calculator strictly for the Wear OS Last Hour Summary screen (WEAR-UI-01 TASK A).
 *
 * Guarantees:
 * - Uses ONLY valid sensor readings with their original `measuredAtUtcMs` timestamps.
 * - Enforces strict patient (`patientHash`) and medical cycle (`cycleId`) isolation.
 * - Rolling 60-minute window (`[nowUtcMs - windowMs, nowUtcMs + maxFutureSkewMs]`).
 * - Never derives values from Workout summary, Baseline, or server medical reports.
 */
object LastHourStatsCalculator {
    const val DEFAULT_WINDOW_MS: Long = 60L * 60L * 1000L
    const val MAX_FUTURE_SKEW_MS: Long = 5_000L
    const val SPO2_MIN_PERCENT: Int = 50
    const val SPO2_MAX_PERCENT: Int = 100

    fun calculateLastHourSummary(
        samples: Iterable<WearUiMetricSample>,
        expectedPatientHash: String?,
        expectedCycleId: String?,
        nowUtcMs: Long,
        windowMs: Long = DEFAULT_WINDOW_MS,
        persistedLatestSpo2: WearUiMetricSample? = null,
    ): LastHourSummarySnapshot {
        val cleanPatient = expectedPatientHash?.trim().orEmpty()
        if (cleanPatient.isEmpty() || nowUtcMs <= 0L || windowMs <= 0L) {
            return LastHourSummarySnapshot()
        }
        val cleanCycle = sanitizeNullableField(expectedCycleId)
        val windowStartMs = nowUtcMs - windowMs
        val windowEndMs = nowUtcMs + MAX_FUTURE_SKEW_MS

        val seenHrKeys = HashSet<String>()
        val hrValues = ArrayList<Int>()

        val seenSpo2Keys = HashSet<String>()
        var latestSpo2Value: Int? = null
        var latestSpo2Ts: Long = Long.MIN_VALUE

        fun considerSpo2Sample(sample: WearUiMetricSample) {
            if (sample.metricType != WearUiMetricType.SPO2) return
            if (sample.patientHash.trim() != cleanPatient) return
            if (sanitizeNullableField(sample.cycleId) != cleanCycle) return
            val ts = sample.measuredAtUtcMs
            // Strictly rolling 60-minute window based on ORIGINAL measurement timestamp (never sync time).
            // Absent or older than 60 minutes -> `--`.
            if (ts < windowStartMs || ts > windowEndMs) return
            val spo2 = sample.value
            if (spo2 !in SPO2_MIN_PERCENT..SPO2_MAX_PERCENT) return
            val dedupKey = "$ts:$spo2"
            if (seenSpo2Keys.add(dedupKey) && ts >= latestSpo2Ts) {
                latestSpo2Ts = ts
                latestSpo2Value = spo2
            }
        }

        if (persistedLatestSpo2 != null) {
            considerSpo2Sample(persistedLatestSpo2)
        }

        for (sample in samples) {
            if (sample.patientHash.trim() != cleanPatient) continue
            if (sanitizeNullableField(sample.cycleId) != cleanCycle) continue
            val ts = sample.measuredAtUtcMs

            when (sample.metricType) {
                WearUiMetricType.HEART_RATE -> {
                    if (ts < windowStartMs || ts > windowEndMs) continue
                    val bpm = sample.value
                    if (bpm !in WearTransportPaths.PULSE_MIN_BPM..WearTransportPaths.PULSE_MAX_BPM) {
                        continue
                    }
                    val dedupKey = "$ts:$bpm"
                    if (seenHrKeys.add(dedupKey)) {
                        hrValues.add(bpm)
                    }
                }
                WearUiMetricType.SPO2 -> {
                    considerSpo2Sample(sample)
                }
            }
        }

        if (hrValues.isEmpty()) {
            return LastHourSummarySnapshot(
                latestSpo2Percent = latestSpo2Value,
                latestSpo2MeasuredAtUtcMs = if (latestSpo2Value != null) latestSpo2Ts else null,
                hrSampleCount = 0,
            )
        }

        hrValues.sort()
        val count = hrValues.size
        val median = if (count % 2 == 1) {
            hrValues[count / 2]
        } else {
            ((hrValues[count / 2 - 1] + hrValues[count / 2]) / 2.0).roundToInt()
        }

        return LastHourSummarySnapshot(
            medianHrBpm = median,
            minHrBpm = hrValues.first(),
            maxHrBpm = hrValues.last(),
            latestSpo2Percent = latestSpo2Value,
            latestSpo2MeasuredAtUtcMs = if (latestSpo2Value != null) latestSpo2Ts else null,
            hrSampleCount = count,
        )
    }
}
