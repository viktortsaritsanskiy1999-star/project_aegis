package com.hai.aegis.wear.service

import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * TECH-01A Remediation Regression Suite (Wear OS):
 * - B-5: Actual production [WearFgsReadinessCoordinator] (sync fail, async fail, timeout,
 *        concurrent STOP/RESET cancellation, successful readiness, recovery after Activity open).
 * - TASK C: Actual production [WearFlushWakeLockController] & [WearTokenizedWakeLockController]
 *           primitives (idempotent alarm->FGS handoff, overlapping Alarm/FGS vs Phone FLUSH_HR
 *           in BOTH directions, overlapping FLUSH_HR#1 & #2 on real commandMutex, timeout expiry,
 *           resetAlarmFgsForStop generation fencing, tokenized WearLiveBpmWakeLock).
 */
class WearTech01aRemediationRegressionTest {

    // =========================================================================
    // B-5: Actual Production WearFgsReadinessCoordinator
    // =========================================================================

    @Test
    fun b5_fgsReadiness_awaitsActualForegroundEntryBeforeReady() = runBlocking {
        val coord = WearFgsReadinessCoordinator()
        val attempt = coord.beginLaunchAttempt()
        val waiter = async { coord.awaitReadiness(attempt, timeoutMs = 1_000L) }

        delay(30L)
        assertFalse(waiter.isCompleted)
        coord.onServiceEnteredForeground()

        assertEquals(WearFgsStartResult.Ready, waiter.await())
        assertTrue(coord.isServiceRunning())
    }

    @Test
    fun b5_fgsReadiness_propagatesAsyncStartForegroundExceptionAsFailed() = runBlocking {
        val coord = WearFgsReadinessCoordinator()
        val attempt = coord.beginLaunchAttempt()
        val waiter = async { coord.awaitReadiness(attempt, timeoutMs = 1_000L) }

        delay(25L)
        coord.onServiceStartFailed("ForegroundServiceStartNotAllowedException")

        val res = waiter.await()
        assertTrue(res is WearFgsStartResult.Failed)
        assertEquals("ForegroundServiceStartNotAllowedException", (res as WearFgsStartResult.Failed).reason)
        assertFalse(coord.isServiceRunning())
    }

    @Test
    fun b5_fgsReadiness_boundedTimeoutAndConcurrentStopResetCancelCleanly() = runBlocking {
        val coord = WearFgsReadinessCoordinator()
        val timedAttempt = coord.beginLaunchAttempt()
        assertEquals(
            WearFgsStartResult.TimedOut,
            coord.awaitReadiness(timedAttempt, timeoutMs = 120L),
        )

        val cancelledAttempt = coord.beginLaunchAttempt()
        val waiter = async { coord.awaitReadiness(cancelledAttempt, timeoutMs = 1_000L) }
        delay(20L)
        val stopGen = coord.onExplicitStopOrReset()
        assertEquals(WearFgsStartResult.CancelledByStopOrReset, waiter.await())
        assertFalse(coord.isServiceRunning())
        assertTrue(stopGen > cancelledAttempt.first)

        // Subsequent foreground recovery succeeds cleanly
        val recoveryAttempt = coord.beginLaunchAttempt()
        launch {
            delay(20L)
            coord.onServiceEnteredForeground()
        }
        assertEquals(WearFgsStartResult.Ready, coord.awaitReadiness(recoveryAttempt, timeoutMs = 1_000L))
    }

    // =========================================================================
    // TASK C: Actual Production WearFlushWakeLockController & WearTokenizedWakeLockController
    // =========================================================================

    @Test
    fun taskC_alarmToFgsDoubleAcquireIsIdempotentAndDoesNotLeakWakeLock() {
        var nowMs = 10_000L
        var hwHeld = false
        var hwReleaseCalls = 0
        val ctrl = WearFlushWakeLockController(
            maxTimeoutMs = 15_000L,
            elapsedMsProvider = { nowMs },
            acquireHardware = { hwHeld = true },
            releaseHardware = {
                hwHeld = false
                hwReleaseCalls++
            },
            isHardwareHeld = { hwHeld },
        )

        // Watch alarm receiver acquires, then FGS onStartCommand acquires same logical hold
        val gen1 = ctrl.acquireAlarmFgs(15_000L)
        nowMs += 40L
        val gen2 = ctrl.acquireAlarmFgs(15_000L)
        assertEquals(gen1, gen2)
        assertTrue(hwHeld)
        assertEquals(1, ctrl.activeOwnerCountForDiagnostics())

        // Single FGS finally release drops hardware WakeLock cleanly (ZERO leak!)
        nowMs += 1_200L
        val heldMs = ctrl.releaseAlarmFgs(expectedGeneration = gen2)
        assertEquals(1_240L, heldMs)
        assertFalse("WakeLock MUST be released after single alarm->FGS release", hwHeld)
        assertEquals(1, hwReleaseCalls)
        assertEquals(0, ctrl.activeOwnerCountForDiagnostics())
    }

    @Test
    fun taskC_overlappingAlarmFgsAndPhoneFlushHrKeepWakeLockHeldInBothDirections() = runBlocking {
        var nowMs = 20_000L
        var hwHeld = false
        val ctrl = WearFlushWakeLockController(
            maxTimeoutMs = 15_000L,
            elapsedMsProvider = { nowMs },
            acquireHardware = { hwHeld = true },
            releaseHardware = { hwHeld = false },
            isHardwareHeld = { hwHeld },
        )

        // Direction 1: Watch Alarm/FGS holds lock -> Phone FLUSH_HR acquires & finishes first -> FGS stays protected!
        val alarmGen = ctrl.acquireAlarmFgs(15_000L)
        nowMs += 100L
        val phoneLease = ctrl.acquireCommandLease(15_000L)
        assertEquals(2, ctrl.activeOwnerCountForDiagnostics())

        nowMs += 50L
        ctrl.releaseCommandLease(phoneLease)
        assertTrue("Watch Alarm/FGS MUST remain protected after Phone FLUSH_HR finishes", hwHeld)
        assertEquals(1, ctrl.activeOwnerCountForDiagnostics())

        nowMs += 2_000L
        val span1 = ctrl.releaseAlarmFgs(alarmGen)
        assertFalse(hwHeld)
        assertEquals(2_150L, span1)

        // Direction 2: Watch Alarm/FGS holds lock -> accepted Phone FLUSH_HR waits -> FGS finishes first -> Phone stays protected!
        nowMs = 40_000L
        val alarmGen2 = ctrl.acquireAlarmFgs(15_000L)
        nowMs += 100L
        val phoneLease2 = ctrl.acquireCommandLease(15_000L)

        nowMs += 500L
        ctrl.releaseAlarmFgs(alarmGen2)
        assertTrue("Phone FLUSH_HR MUST remain protected after Watch Alarm/FGS finishes", hwHeld)
        assertEquals(1, ctrl.activeOwnerCountForDiagnostics())

        nowMs += 1_500L
        val span2 = ctrl.releaseCommandLease(phoneLease2)
        assertFalse(hwHeld)
        assertEquals(2_100L, span2)
        assertEquals(0, ctrl.activeOwnerCountForDiagnostics())
    }

    @Test
    fun taskC_backToBackPhoneFlushCommandsOnRealCommandMutexNeverDropSecondHold() = runBlocking {
        var nowMs = 50_000L
        var hwHeld = false
        val commandMutex = Mutex()
        val ctrl = WearFlushWakeLockController(
            maxTimeoutMs = 15_000L,
            elapsedMsProvider = { nowMs },
            acquireHardware = { hwHeld = true },
            releaseHardware = { hwHeld = false },
            isHardwareHeld = { hwHeld },
        )

        val lease1 = ctrl.acquireCommandLease(15_000L)
        val lease2 = ctrl.acquireCommandLease(15_000L)
        var secondSawWakeLockHeld = false

        val job1 = async {
            try {
                commandMutex.withLock {
                    nowMs += 300L
                    delay(30L)
                }
            } finally {
                ctrl.releaseCommandLease(lease1)
            }
        }
        val job2 = async {
            delay(10L)
            try {
                commandMutex.withLock {
                    secondSawWakeLockHeld = hwHeld
                    nowMs += 500L
                }
            } finally {
                ctrl.releaseCommandLease(lease2)
            }
        }
        job1.await()
        job2.await()

        assertTrue("Second FLUSH_HR MUST still have WakeLock held after first releases", secondSawWakeLockHeld)
        assertFalse("WakeLock MUST be released after both commands finish", hwHeld)
        assertEquals(0, ctrl.activeOwnerCountForDiagnostics())
        assertEquals(800L, ctrl.snapshot().lastHeldMs)
    }

    @Test
    fun taskC_resetAlarmFgsGenerationFencingAndTimeoutExpiryPreventPermanentLock() {
        var nowMs = 70_000L
        var hwHeld = false
        val ctrl = WearFlushWakeLockController(
            maxTimeoutMs = 15_000L,
            elapsedMsProvider = { nowMs },
            acquireHardware = { hwHeld = true },
            releaseHardware = { hwHeld = false },
            isHardwareHeld = { hwHeld },
        )

        // Stale generation release cannot drop a newer alarm/FGS hold
        val oldGen = ctrl.acquireAlarmFgs(15_000L)
        ctrl.resetAlarmFgsForStop()
        assertFalse(hwHeld)
        val newGen = ctrl.acquireAlarmFgs(15_000L)
        ctrl.releaseAlarmFgs(expectedGeneration = oldGen)
        assertTrue("Stale generation release MUST NOT drop newer alarm/FGS hold", hwHeld)
        ctrl.releaseAlarmFgs(expectedGeneration = newGen)
        assertFalse(hwHeld)

        // Timeout expiry prunes abandoned lease automatically (never permanent)
        ctrl.acquireCommandLease(5_000L)
        assertEquals(1, ctrl.activeOwnerCountForDiagnostics())
        nowMs += 6_000L
        assertEquals(0, ctrl.activeOwnerCountForDiagnostics())
    }

    @Test
    fun taskC_tokenizedLiveBpmWakeLockIgnoresStaleFinallyAfterForceReleaseAll() {
        var nowMs = 90_000L
        var hwHeld = false
        val liveCtrl = WearTokenizedWakeLockController(
            maxTimeoutMs = 5_000L,
            elapsedMsProvider = { nowMs },
            acquireHardware = { hwHeld = true },
            releaseHardware = { hwHeld = false },
            isHardwareHeld = { hwHeld },
        )

        val oldSessionLease = liveCtrl.acquireLease(5_000L)
        assertTrue(hwHeld)

        // RESET_PATIENT_BINDING calls forceReleaseAll()
        liveCtrl.forceReleaseAll()
        assertFalse(hwHeld)

        // New session acquires a fresh tokenized lease
        val newSessionLease = liveCtrl.acquireLease(5_000L)
        assertTrue(hwHeld)

        // Old session's late finally calls releaseLease(oldSessionLease) -> strict NO-OP!
        assertFalse(liveCtrl.releaseLease(oldSessionLease))
        assertTrue("Stale finally MUST NOT drop newer session's tokenized live BPM WakeLock", hwHeld)
        assertEquals(1, liveCtrl.activeLeaseCount())

        // New session releases cleanly
        assertTrue(liveCtrl.releaseLease(newSessionLease))
        assertFalse(hwHeld)
        assertEquals(0, liveCtrl.activeLeaseCount())
    }
}
