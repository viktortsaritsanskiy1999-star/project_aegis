package com.hai.aegis.wear.service

import com.hai.aegis.wear.transport.sanitizeNullableField
import org.json.JSONObject

/**
 * Pure, deterministic HR-02B scheduler reliability & diagnostic metadata attached per flush cycle.
 *
 * Truthfully distinguishes:
 * - True screen-off automatic wakeups (`screenInteractiveAtTrigger == false`) vs manual screen-on wakes.
 * - OS scheduling preconditions (`canScheduleExactAlarms`, `ignoringBatteryOptimizations`).
 * - Honest timely-monitoring degradation whenever Doze 9-minute throttling or missing permissions
 *   prevent meeting the authoritative cadence (`300s` normal, `120s` recovery, `60s` workout, `30s` mode2).
 * - Bounded WakeLock duty cycle (`lastWakeLockHeldMs`, `cumulativeWakeLockHeldMs`) & Watch battery %.
 */
data class WearSchedulerDiagnostics(
    val triggerSource: String = "unknown", // alarm_exact | alarm_inexact | command_flush_hr | priority_critical
    val canScheduleExactAlarms: Boolean = false,
    val ignoringBatteryOptimizations: Boolean = false,
    val screenInteractiveAtTrigger: Boolean? = null,
    val plannedCadenceSeconds: Int = 300,
    val lastSchedulerDelayMs: Long? = null,
    val consecutiveDelayedCycles: Int = 0,
    val schedulerDegraded: Boolean = false,
    val schedulerDegradationReason: String? = null,
    val lastWakeLockHeldMs: Long = 0L,
    val cumulativeWakeLockHeldMs: Long = 0L,
    val wakeLockAcquisitions: Long = 0L,
    val watchBatteryPct: Int? = null,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("trigger_source", triggerSource)
        put("can_schedule_exact_alarms", canScheduleExactAlarms)
        put("ignoring_battery_optimizations", ignoringBatteryOptimizations)
        if (screenInteractiveAtTrigger != null) {
            put("screen_interactive_at_trigger", screenInteractiveAtTrigger)
        }
        put("planned_cadence_seconds", plannedCadenceSeconds)
        if (lastSchedulerDelayMs != null) put("last_scheduler_delay_ms", lastSchedulerDelayMs)
        put("consecutive_delayed_cycles", consecutiveDelayedCycles)
        put("scheduler_degraded", schedulerDegraded)
        sanitizeNullableField(schedulerDegradationReason)?.let { put("scheduler_degradation_reason", it) }
        put("last_wakelock_held_ms", lastWakeLockHeldMs)
        put("cumulative_wakelock_held_ms", cumulativeWakeLockHeldMs)
        put("wakelock_acquisitions", wakeLockAcquisitions)
        if (watchBatteryPct != null && watchBatteryPct in 0..100) {
            put("watch_battery_pct", watchBatteryPct)
        }
    }

    companion object {
        fun fromJson(obj: JSONObject?): WearSchedulerDiagnostics {
            if (obj == null) return WearSchedulerDiagnostics()
            return WearSchedulerDiagnostics(
                triggerSource = sanitizeNullableField(obj.optString("trigger_source", "")) ?: "unknown",
                canScheduleExactAlarms = obj.optBoolean("can_schedule_exact_alarms", false),
                ignoringBatteryOptimizations = obj.optBoolean("ignoring_battery_optimizations", false),
                screenInteractiveAtTrigger = if (obj.has("screen_interactive_at_trigger") && !obj.isNull("screen_interactive_at_trigger")) {
                    obj.optBoolean("screen_interactive_at_trigger")
                } else {
                    null
                },
                plannedCadenceSeconds = obj.optInt("planned_cadence_seconds", 300),
                lastSchedulerDelayMs = if (obj.has("last_scheduler_delay_ms") && !obj.isNull("last_scheduler_delay_ms")) {
                    obj.optLong("last_scheduler_delay_ms")
                } else {
                    null
                },
                consecutiveDelayedCycles = obj.optInt("consecutive_delayed_cycles", 0),
                schedulerDegraded = obj.optBoolean("scheduler_degraded", false),
                schedulerDegradationReason = sanitizeNullableField(obj.optString("scheduler_degradation_reason", "")),
                lastWakeLockHeldMs = obj.optLong("last_wakelock_held_ms", 0L).coerceAtLeast(0L),
                cumulativeWakeLockHeldMs = obj.optLong("cumulative_wakelock_held_ms", 0L).coerceAtLeast(0L),
                wakeLockAcquisitions = obj.optLong("wakelock_acquisitions", 0L).coerceAtLeast(0L),
                watchBatteryPct = if (obj.has("watch_battery_pct") && !obj.isNull("watch_battery_pct")) {
                    obj.optInt("watch_battery_pct").takeIf { it in 0..100 }
                } else {
                    null
                },
            )
        }
    }
}

/**
 * Pure HR-02B reliability policy evaluating whether the active Wear OS AlarmManager scheduler
 * can reliably satisfy the target cadence (`300s` / `120s` / `60s` / `30s`) under Android Doze.
 *
 * Grounded in AOSP `AlarmManagerService`:
 * - Without `PowerManager.isIgnoringBatteryOptimizations()` (`mDeviceIdleUserWhitelist`),
 *   `setAndAllowWhileIdle` and `setExactAndAllowWhileIdle` are both capped at ~1 firing per
 *   9 minutes (`540s` = `ALLOW_WHILE_IDLE_LONG_TIME`) in Doze, regardless of `SCHEDULE_EXACT_ALARM`.
 * - Without `canScheduleExactAlarms()`, Android falls back to inexact batching.
 * - Whenever preconditions are unmet OR observed `schedulerDelayMs` exceeds the acceptable
 *   cadence budget, timely monitoring is honestly flagged `schedulerDegraded = true`.
 */
object WearSchedulerReliabilityPolicy {
    /** AOSP `AlarmManagerService` `ALLOW_WHILE_IDLE_LONG_TIME` floor in Doze (9 minutes). */
    const val AOSP_DOZE_ALLOW_WHILE_IDLE_FLOOR_SEC = 540

    /**
     * Maximum acceptable scheduler delay for a cycle before flagging timely-monitoring degradation:
     * - Normal 300s -> 60s tolerance (20%)
     * - Recovery 120s -> 30s tolerance (25%)
     * - Workout 60s -> 20s tolerance
     * - Mode 2 30s -> 15s tolerance
     */
    fun maxAcceptableDelayMs(plannedCadenceSeconds: Int): Long = when {
        plannedCadenceSeconds <= 30 -> 15_000L
        plannedCadenceSeconds <= 60 -> 20_000L
        plannedCadenceSeconds <= 120 -> 30_000L
        else -> 60_000L
    }

    fun evaluate(
        triggerSource: String,
        plannedCadenceSeconds: Int,
        canScheduleExactAlarms: Boolean,
        ignoringBatteryOptimizations: Boolean,
        screenInteractiveAtTrigger: Boolean?,
        schedulerDelayMs: Long?,
        previousConsecutiveDelayed: Int,
        lastWakeLockHeldMs: Long,
        cumulativeWakeLockHeldMs: Long,
        wakeLockAcquisitions: Long,
        watchBatteryPct: Int?,
    ): WearSchedulerDiagnostics {
        val delayBudgetMs = maxAcceptableDelayMs(plannedCadenceSeconds)
        val cycleDelayed = schedulerDelayMs != null && schedulerDelayMs > delayBudgetMs
        val nextConsecutiveDelayed = if (schedulerDelayMs == null) {
            previousConsecutiveDelayed
        } else if (cycleDelayed) {
            previousConsecutiveDelayed + 1
        } else {
            0
        }

        val reasons = mutableListOf<String>()
        if (!canScheduleExactAlarms) {
            reasons.add("exact_alarm_permission_missing")
        }
        if (plannedCadenceSeconds < AOSP_DOZE_ALLOW_WHILE_IDLE_FLOOR_SEC && !ignoringBatteryOptimizations) {
            reasons.add("battery_optimization_active_doze_9m_floor")
        }
        if (cycleDelayed) {
            reasons.add("scheduler_delay_exceeded_${delayBudgetMs / 1000}s")
        }

        val degraded = reasons.isNotEmpty()
        return WearSchedulerDiagnostics(
            triggerSource = triggerSource,
            canScheduleExactAlarms = canScheduleExactAlarms,
            ignoringBatteryOptimizations = ignoringBatteryOptimizations,
            screenInteractiveAtTrigger = screenInteractiveAtTrigger,
            plannedCadenceSeconds = plannedCadenceSeconds,
            lastSchedulerDelayMs = schedulerDelayMs,
            consecutiveDelayedCycles = nextConsecutiveDelayed,
            schedulerDegraded = degraded,
            schedulerDegradationReason = if (degraded) reasons.joinToString(",") else null,
            lastWakeLockHeldMs = lastWakeLockHeldMs.coerceAtLeast(0L),
            cumulativeWakeLockHeldMs = cumulativeWakeLockHeldMs.coerceAtLeast(0L),
            wakeLockAcquisitions = wakeLockAcquisitions.coerceAtLeast(0L),
            watchBatteryPct = watchBatteryPct?.takeIf { it in 0..100 },
        )
    }
}
