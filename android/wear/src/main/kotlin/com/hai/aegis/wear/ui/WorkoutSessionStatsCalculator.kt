package com.hai.aegis.wear.ui

import com.hai.aegis.wear.transport.WearTransportPaths
import com.hai.aegis.wear.transport.WearWorkoutSeedStats
import com.hai.aegis.wear.transport.sanitizeNullableField
import java.util.Locale
import kotlin.math.roundToInt

data class ActiveWearWorkoutSession(
    val sessionId: String,
    val patientHash: String,
    val cycleId: String? = null,
    val startedAtUtcMs: Long,
    val isStartedAtAuthoritative: Boolean = true,
    val seedStats: WearWorkoutSeedStats? = null,
)

data class LiveHrUiSample(
    val bpm: Int,
    val measuredAtUtcMs: Long,
    val statusCode: Int,
)

data class WorkoutUiStatsSnapshot(
    val minBpm: Int? = null,
    val avgBpm: Int? = null,
    val maxBpm: Int? = null,
    val sampleCount: Int = 0,
)

/**
 * Pure Kotlin calculator for the Wear OS Workout Monitoring screen (WEAR-UI-01 TASK B).
 *
 * Mirrors existing Phone & Backend WorkoutSession contracts:
 * - Timer strictly computed from authoritative server `started_at_utc_ms` (`HH:MM:SS`).
 * - Live BPM staleness strictly enforces the existing 15-second freshness window (`--` when stale/missing).
 * - Session-isolated MIN / AVG / MAX derived from valid HR readings belonging to the active
 *   `WorkoutSession` (patient + cycle + `>= started_at`), with lossless merge of optional server seed
 *   when the Watch joined/restarted mid-session.
 */
object WorkoutSessionStatsCalculator {
    const val LIVE_BPM_MAX_AGE_MS: Long = 15_000L
    const val LIVE_BPM_MAX_FUTURE_SKEW_MS: Long = 10_000L
    private const val SEED_EARLIEST_GAP_TOLERANCE_MS: Long = 5_000L

    fun formatElapsedHhMmSs(startedAtUtcMs: Long, nowUtcMs: Long): String {
        if (startedAtUtcMs <= 0L || nowUtcMs <= 0L) return "00:00:00"
        val totalSeconds = ((nowUtcMs - startedAtUtcMs) / 1_000L).coerceAtLeast(0L)
        val hours = totalSeconds / 3_600L
        val minutes = (totalSeconds % 3_600L) / 60L
        val seconds = totalSeconds % 60L
        return String.format(Locale.US, "%02d:%02d:%02d", hours, minutes, seconds)
    }

    fun resolveLiveWorkoutBpm(
        latestSample: LiveHrUiSample?,
        isHeartRateTracking: Boolean,
        nowUtcMs: Long,
        maxAgeMs: Long = LIVE_BPM_MAX_AGE_MS,
        maxFutureSkewMs: Long = LIVE_BPM_MAX_FUTURE_SKEW_MS,
    ): Int? {
        if (!isHeartRateTracking || latestSample == null || nowUtcMs <= 0L) return null
        if (latestSample.statusCode != 1) return null
        if (latestSample.bpm !in WearTransportPaths.PULSE_MIN_BPM..WearTransportPaths.PULSE_MAX_BPM) {
            return null
        }
        val ageMs = nowUtcMs - latestSample.measuredAtUtcMs
        if (ageMs > maxAgeMs || ageMs < -maxFutureSkewMs) {
            return null
        }
        return latestSample.bpm
    }

    fun calculateWorkoutStats(
        session: ActiveWearWorkoutSession,
        samples: Iterable<WearUiMetricSample>,
        expectedPatientHash: String?,
        expectedCycleId: String?,
    ): WorkoutUiStatsSnapshot {
        val cleanPatient = expectedPatientHash?.trim().orEmpty()
        val cleanSessionId = session.sessionId.trim()
        if (cleanPatient.isEmpty() || cleanSessionId.isEmpty() || session.patientHash.trim() != cleanPatient) {
            return WorkoutUiStatsSnapshot()
        }
        val cleanCycle = sanitizeNullableField(expectedCycleId)
        val sessionCycle = sanitizeNullableField(session.cycleId)
        if (sessionCycle != cleanCycle) {
            return WorkoutUiStatsSnapshot()
        }

        val seenKeys = HashSet<String>()
        val localSamples = ArrayList<Pair<Long, Int>>()
        for (sample in samples) {
            if (sample.metricType != WearUiMetricType.HEART_RATE) continue
            if (sample.patientHash.trim() != cleanPatient) continue
            if (sanitizeNullableField(sample.cycleId) != cleanCycle) continue
            val sampleSid = sanitizeNullableField(sample.sessionId)
            // Exclude readings explicitly belonging to a different workout session
            if (sampleSid != null && sampleSid != cleanSessionId) continue
            if (sample.measuredAtUtcMs < session.startedAtUtcMs) continue
            val bpm = sample.value
            if (bpm !in WearTransportPaths.PULSE_MIN_BPM..WearTransportPaths.PULSE_MAX_BPM) continue
            val key = "${sample.measuredAtUtcMs}:$bpm"
            if (seenKeys.add(key)) {
                localSamples.add(sample.measuredAtUtcMs to bpm)
            }
        }

        val seed = session.seedStats?.takeIf { it.count > 0 }
        if (localSamples.isEmpty()) {
            if (seed == null) return WorkoutUiStatsSnapshot()
            val avg = (seed.sumBpm.toDouble() / seed.count.toDouble()).roundToInt()
            return WorkoutUiStatsSnapshot(
                minBpm = seed.minBpm,
                avgBpm = avg,
                maxBpm = seed.maxBpm,
                sampleCount = seed.count,
            )
        }

        val localEarliestTs = localSamples.minOf { it.first }
        val shouldMergeWithSeed = seed != null &&
            seed.earliestMeasuredAtUtcMs > 0L &&
            localEarliestTs > seed.earliestMeasuredAtUtcMs + SEED_EARLIEST_GAP_TOLERANCE_MS

        if (shouldMergeWithSeed) {
            val s = seed!!
            var minVal = s.minBpm
            var maxVal = s.maxBpm
            var sumVal = s.sumBpm
            var count = s.count
            for ((ts, bpm) in localSamples) {
                if (ts <= s.lastMeasuredAtUtcMs) continue
                if (bpm < minVal) minVal = bpm
                if (bpm > maxVal) maxVal = bpm
                sumVal += bpm.toLong()
                count += 1
            }
            val avg = (sumVal.toDouble() / count.toDouble()).roundToInt()
            return WorkoutUiStatsSnapshot(
                minBpm = minVal,
                avgBpm = avg,
                maxBpm = maxVal,
                sampleCount = count,
            )
        }

        var minVal = Int.MAX_VALUE
        var maxVal = Int.MIN_VALUE
        var sumVal = 0L
        for ((_, bpm) in localSamples) {
            if (bpm < minVal) minVal = bpm
            if (bpm > maxVal) maxVal = bpm
            sumVal += bpm.toLong()
        }
        val count = localSamples.size
        val avg = (sumVal.toDouble() / count.toDouble()).roundToInt()
        return WorkoutUiStatsSnapshot(
            minBpm = minVal,
            avgBpm = avg,
            maxBpm = maxVal,
            sampleCount = count,
        )
    }
}
