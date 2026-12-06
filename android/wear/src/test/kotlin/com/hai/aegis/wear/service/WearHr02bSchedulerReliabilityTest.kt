package com.hai.aegis.wear.service

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WearHr02bSchedulerReliabilityTest {

    @Test
    fun policy_flagsHonestDegradationWhenDoze9mFloorOrExactAlarmMissing() {
        // Missing BOTH exact alarm and battery exemption -> honestly degraded
        val d1 = WearSchedulerReliabilityPolicy.evaluate(
            triggerSource = "alarm_inexact",
            plannedCadenceSeconds = 300,
            canScheduleExactAlarms = false,
            ignoringBatteryOptimizations = false,
            screenInteractiveAtTrigger = false,
            schedulerDelayMs = 233_605L,
            previousConsecutiveDelayed = 0,
            lastWakeLockHeldMs = 850L,
            cumulativeWakeLockHeldMs = 850L,
            wakeLockAcquisitions = 1L,
            watchBatteryPct = 88,
        )
        assertTrue(d1.schedulerDegraded)
        assertEquals(1, d1.consecutiveDelayedCycles)
        assertTrue(d1.schedulerDegradationReason!!.contains("exact_alarm_permission_missing"))
        assertTrue(d1.schedulerDegradationReason!!.contains("battery_optimization_active_doze_9m_floor"))
        assertTrue(d1.schedulerDegradationReason!!.contains("scheduler_delay_exceeded_60s"))
        assertEquals(false, d1.screenInteractiveAtTrigger)
        assertEquals(88, d1.watchBatteryPct)

        // Exact alarm granted, but battery optimization STILL active -> still honestly flagged degraded!
        val d2 = WearSchedulerReliabilityPolicy.evaluate(
            triggerSource = "alarm_exact",
            plannedCadenceSeconds = 300,
            canScheduleExactAlarms = true,
            ignoringBatteryOptimizations = false,
            screenInteractiveAtTrigger = false,
            schedulerDelayMs = 1_200L,
            previousConsecutiveDelayed = 1,
            lastWakeLockHeldMs = 700L,
            cumulativeWakeLockHeldMs = 1_550L,
            wakeLockAcquisitions = 2L,
            watchBatteryPct = 87,
        )
        assertTrue(d2.schedulerDegraded)
        assertEquals(0, d2.consecutiveDelayedCycles)
        assertEquals("battery_optimization_active_doze_9m_floor", d2.schedulerDegradationReason)
    }

    @Test
    fun policy_reportsHealthyOnlyWhenBothPreconditionsMetAndDelayWithinCadenceBudget() {
        for ((cadenceSec, goodDelayMs, badDelayMs) in listOf(
            Triple(300, 3_500L, 65_000L),
            Triple(120, 2_000L, 35_000L),
            Triple(60, 1_500L, 25_000L),
            Triple(30, 800L, 18_000L),
        )) {
            val ok = WearSchedulerReliabilityPolicy.evaluate(
                triggerSource = "alarm_exact",
                plannedCadenceSeconds = cadenceSec,
                canScheduleExactAlarms = true,
                ignoringBatteryOptimizations = true,
                screenInteractiveAtTrigger = false,
                schedulerDelayMs = goodDelayMs,
                previousConsecutiveDelayed = 2,
                lastWakeLockHeldMs = 620L,
                cumulativeWakeLockHeldMs = 3_100L,
                wakeLockAcquisitions = 5L,
                watchBatteryPct = 91,
            )
            assertFalse("Expected healthy for cadence=$cadenceSec delay=$goodDelayMs", ok.schedulerDegraded)
            assertNull(ok.schedulerDegradationReason)
            assertEquals(0, ok.consecutiveDelayedCycles)

            val delayed = WearSchedulerReliabilityPolicy.evaluate(
                triggerSource = "alarm_exact",
                plannedCadenceSeconds = cadenceSec,
                canScheduleExactAlarms = true,
                ignoringBatteryOptimizations = true,
                screenInteractiveAtTrigger = false,
                schedulerDelayMs = badDelayMs,
                previousConsecutiveDelayed = 0,
                lastWakeLockHeldMs = 620L,
                cumulativeWakeLockHeldMs = 3_720L,
                wakeLockAcquisitions = 6L,
                watchBatteryPct = 90,
            )
            assertTrue("Expected degraded for cadence=$cadenceSec delay=$badDelayMs", delayed.schedulerDegraded)
            assertEquals(1, delayed.consecutiveDelayedCycles)
        }
    }

    @Test
    fun diagnostics_jsonRoundTripPreservesAllFields() {
        val orig = WearSchedulerDiagnostics(
            triggerSource = "alarm_exact",
            canScheduleExactAlarms = true,
            ignoringBatteryOptimizations = true,
            screenInteractiveAtTrigger = false,
            plannedCadenceSeconds = 300,
            lastSchedulerDelayMs = 412L,
            consecutiveDelayedCycles = 0,
            schedulerDegraded = false,
            schedulerDegradationReason = null,
            lastWakeLockHeldMs = 780L,
            cumulativeWakeLockHeldMs = 4_680L,
            wakeLockAcquisitions = 6L,
            watchBatteryPct = 84,
        )
        val parsed = WearSchedulerDiagnostics.fromJson(orig.toJson())
        assertEquals(orig, parsed)
    }

    @Test
    fun policy_evaluatesPhoneDataLayerFlushTruthfully() {
        val healthy = WearSchedulerReliabilityPolicy.evaluate(
            triggerSource = "phone_datalayer_exact",
            plannedCadenceSeconds = 300,
            canScheduleExactAlarms = true,
            ignoringBatteryOptimizations = true,
            screenInteractiveAtTrigger = false,
            schedulerDelayMs = 1_450L,
            previousConsecutiveDelayed = 0,
            lastWakeLockHeldMs = 920L,
            cumulativeWakeLockHeldMs = 2_760L,
            wakeLockAcquisitions = 3L,
            watchBatteryPct = 79,
        )
        assertFalse(healthy.schedulerDegraded)
        assertNull(healthy.schedulerDegradationReason)
        assertEquals("phone_datalayer_exact", healthy.triggerSource)
        assertEquals(false, healthy.screenInteractiveAtTrigger)

        val delayed = WearSchedulerReliabilityPolicy.evaluate(
            triggerSource = "phone_datalayer_exact",
            plannedCadenceSeconds = 30,
            canScheduleExactAlarms = true,
            ignoringBatteryOptimizations = true,
            screenInteractiveAtTrigger = false,
            schedulerDelayMs = 19_000L,
            previousConsecutiveDelayed = 0,
            lastWakeLockHeldMs = 920L,
            cumulativeWakeLockHeldMs = 3_680L,
            wakeLockAcquisitions = 4L,
            watchBatteryPct = 79,
        )
        assertTrue(delayed.schedulerDegraded)
        assertEquals("scheduler_delay_exceeded_15s", delayed.schedulerDegradationReason)
    }
}
