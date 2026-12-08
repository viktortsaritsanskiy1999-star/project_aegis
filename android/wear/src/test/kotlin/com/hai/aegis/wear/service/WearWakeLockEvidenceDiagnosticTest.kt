package com.hai.aegis.wear.service

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.async
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * TECH-01A TASK C — Deterministic Read-Only Diagnostic Verification of Existing WakeLock Behavior.
 *
 * Strictly does NOT alter production WakeLock logic (`WearFlushWakeLockHandoff`,
 * `WearLiveBpmWakeLock`, `PhoneWatchFlushScheduler`).
 *
 * Models the exact non-reference-counted (`setReferenceCounted(false)`) WakeLock state transitions
 * of the unchanged production files alongside real `kotlinx.coroutines.sync.Mutex` (`commandMutex`)
 * to produce reproducible execution traces for Scenarios 1, 2, 3, and 4.
 */
class WearWakeLockEvidenceDiagnosticTest {

    private class FakeNonRefCountedWakeLock(
        val tag: String,
        val maxTimeoutMs: Long,
        private val nowMsProvider: () -> Long,
    ) {
        var isHeld: Boolean = false
            private set
        var expiresAtMs: Long = 0L
            private set
        var acquireCalls: Int = 0
            private set
        var releaseCalls: Int = 0
            private set
        val trace = mutableListOf<String>()

        fun acquire(timeoutMs: Long, caller: String) {
            val now = nowMsProvider()
            val clamped = timeoutMs.coerceIn(1_000L, maxTimeoutMs)
            isHeld = true
            expiresAtMs = now + clamped
            acquireCalls += 1
            trace.add("t=${now}ms ACQUIRE[$tag] caller=$caller timeout=${clamped}ms -> isHeld=$isHeld")
        }

        fun release(caller: String) {
            val now = nowMsProvider()
            if (isHeld) {
                isHeld = false
                expiresAtMs = 0L
                releaseCalls += 1
                trace.add("t=${now}ms RELEASE[$tag] caller=$caller -> isHeld=$isHeld")
            } else {
                trace.add("t=${now}ms RELEASE_NOOP[$tag] caller=$caller (already unheld)")
            }
        }
    }

    /** Exact line-by-line mirror of unchanged `WearFlushWakeLockHandoff.kt:24-67`. */
    private class UnchangedWearFlushWakeLockModel(
        private val wl: FakeNonRefCountedWakeLock,
        private val nowMsProvider: () -> Long,
    ) {
        var acquiredAtElapsedMs: Long = 0L
        var lastHeldMs: Long = 0L
        var cumulativeHeldMs: Long = 0L
        var acquisitions: Long = 0L

        fun acquireBounded(caller: String, timeoutMs: Long = 15_000L) {
            val nowElapsed = nowMsProvider()
            if (!wl.isHeld) {
                acquiredAtElapsedMs = nowElapsed
                acquisitions += 1L
            }
            wl.acquire(timeoutMs, caller)
        }

        fun release(caller: String): Long {
            val nowElapsed = nowMsProvider()
            var heldNow = 0L
            if (acquiredAtElapsedMs > 0L) {
                heldNow = (nowElapsed - acquiredAtElapsedMs).coerceIn(0L, 15_000L)
                lastHeldMs = heldNow
                cumulativeHeldMs += heldNow
                acquiredAtElapsedMs = 0L
            }
            if (wl.isHeld) {
                wl.release(caller)
            }
            return heldNow
        }
    }

    /** Exact line-by-line mirror of unchanged `WearLiveBpmWakeLock` (`WearFlushWakeLockHandoff.kt:96-135`). */
    private class UnchangedWearLiveBpmWakeLockModel(
        private val wl: FakeNonRefCountedWakeLock,
    ) {
        var activeHoldCount: Int = 0

        fun acquireBounded(caller: String, timeoutMs: Long = 5_000L) {
            activeHoldCount += 1
            wl.acquire(timeoutMs, "$caller(count=$activeHoldCount)")
        }

        fun release(caller: String) {
            if (activeHoldCount > 0) {
                activeHoldCount -= 1
            }
            if (activeHoldCount > 0) {
                wl.trace.add("DEFER_RELEASE[${wl.tag}] caller=$caller remainingCount=$activeHoldCount")
                return
            }
            if (wl.isHeld) {
                wl.release("$caller(count=0)")
            }
        }

        fun forceReleaseAll(caller: String) {
            activeHoldCount = 0
            if (wl.isHeld) {
                wl.release("$caller(forceReleaseAll)")
            }
        }
    }

    @Test
    fun scenario1_and_scenario4_overlappingFlushOperations_reproduceOwnershipInvariantViolation() = runBlocking {
        var clockMs = 1_000L
        val wl = FakeNonRefCountedWakeLock("aegis:wear_scheduled_flush_handoff", 15_000L) { clockMs }
        val handoff = UnchangedWearFlushWakeLockModel(wl) { clockMs }
        val commandMutex = Mutex()

        // Sub-case 4B / Scenario 1: Back-to-back Phone FLUSH_HR #1 and FLUSH_HR #2
        // Production call sites:
        // - AegisWearCommandListenerService.kt:33 -> WearFlushWakeLockHandoff.acquireBounded(this)
        // - WearSensorRuntime.kt:682-699 -> scope.launch { try { handleIncomingCommand(cmd) } finally { WearFlushWakeLockHandoff.release() } }
        // - WearSensorRuntime.kt:709 -> commandMutex.withLock { ... }
        val op1EnteredMutex = CompletableDeferred<Unit>()
        val allowOp1Finish = CompletableDeferred<Unit>()
        var wlHeldWhenOp2EnteredMutex: Boolean? = null

        // t=1000ms: FLUSH_HR #1 arrives in onMessageReceived -> acquires WakeLock BEFORE commandMutex
        handoff.acquireBounded("FLUSH_HR#1_onMessageReceived")
        assertTrue(wl.isHeld)

        val job1 = async {
            try {
                commandMutex.withLock {
                    op1EnteredMutex.complete(Unit)
                    allowOp1Finish.await()
                }
            } finally {
                clockMs = 1_250L
                handoff.release("FLUSH_HR#1_finally")
            }
        }

        op1EnteredMutex.await()

        // t=1100ms: FLUSH_HR #2 arrives while #1 holds commandMutex -> acquires same non-ref-counted WakeLock
        clockMs = 1_100L
        handoff.acquireBounded("FLUSH_HR#2_onMessageReceived")
        assertTrue(wl.isHeld)
        // Accounting anomaly: second acquisition is skipped because wl.isHeld was already true
        assertEquals(1L, handoff.acquisitions)

        val op2Started = CompletableDeferred<Unit>()
        val job2 = async {
            try {
                op2Started.complete(Unit)
                commandMutex.withLock {
                    // Record lock state right as FLUSH_HR #2 actually begins executing inside commandMutex
                    wlHeldWhenOp2EnteredMutex = wl.isHeld
                }
            } finally {
                clockMs = 1_500L
                handoff.release("FLUSH_HR#2_finally")
            }
        }

        op2Started.await()
        // Allow #1 to finish and execute finally -> WearFlushWakeLockHandoff.release()
        allowOp1Finish.complete(Unit)
        job1.await()
        job2.await()

        // EVIDENCE (Scenario 1 & Scenario 4B):
        // Expected invariant: wl.isHeld == true while FLUSH_HR #2 is pending/executing inside commandMutex.
        // Actual unchanged behavior: FLUSH_HR #1's finally unconditionally released the singleton WakeLock,
        // so wl.isHeld became FALSE before FLUSH_HR #2 ran, and FLUSH_HR #2 recorded heldMs=0L.
        assertEquals(false, wlHeldWhenOp2EnteredMutex)
        assertFalse(wl.isHeld)
        assertEquals(250L, handoff.cumulativeHeldMs) // Op2's 250ms execution not accounted
    }

    @Test
    fun scenario4A_phoneFlushIntersectsWatchdogAlarmFgs_reproducesPrematureDrop() {
        var clockMs = 5_000L
        val wl = FakeNonRefCountedWakeLock("aegis:wear_scheduled_flush_handoff", 15_000L) { clockMs }
        val handoff = UnchangedWearFlushWakeLockModel(wl) { clockMs }

        // t=5000ms: Watch watchdog alarm fires (WearFlushAlarmReceiver.kt:43 -> WearSensorForegroundService.kt:200)
        handoff.acquireBounded("WatchAlarm_WearFlushAlarmReceiver")
        clockMs = 5_050L
        handoff.acquireBounded("WatchFGS_executeScheduledFlush")
        assertTrue(wl.isHeld)

        // t=5100ms: Phone FLUSH_HR arrives (AegisWearCommandListenerService.kt:33) and is fast-rejected
        // as duplicate/stale (WearSensorRuntime.kt:749-792) -> runs finally { release() } at t=5120ms
        clockMs = 5_100L
        handoff.acquireBounded("Phone_FLUSH_HR_onMessageReceived")
        clockMs = 5_120L
        val heldPhone = handoff.release("Phone_FLUSH_HR_fastReject_finally")

        // EVIDENCE (Scenario 4A): Watch FGS flush is STILL executing, yet wl.isHeld is now FALSE!
        assertFalse("Unchanged WearFlushWakeLockHandoff dropped WakeLock while Watch FGS flush still active", wl.isHeld)
        assertEquals(120L, heldPhone)

        // When Watch FGS finishes at t=6500ms, release() sees acquiredAtElapsedMs == 0L -> heldMs = 0L
        clockMs = 6_500L
        val heldFgs = handoff.release("WatchFGS_finally")
        assertEquals(0L, heldFgs)
    }

    @Test
    fun scenario1_phoneFlushScheduler_cancelOrOverlapDropsActiveAlarmWakeLock() {
        var clockMs = 10_000L
        val wl = FakeNonRefCountedWakeLock("Aegis:PhoneWatchFlushHandoff", 12_000L) { clockMs }

        // Production call sites:
        // - PhoneWatchFlushAlarmReceiver.kt:42 -> acquireBoundedWakeLock()
        // - PhoneWatchFlushScheduler.kt:178 -> cancelScheduleLocked() -> releaseBoundedWakeLock()
        wl.acquire(12_000L, "PhoneWatchFlushAlarmReceiver#1")
        assertTrue(wl.isHeld)

        // Concurrent cancelSchedule() or overlapping AlarmReceiver#2 finish
        clockMs = 10_200L
        wl.release("PhoneWatchFlushScheduler.cancelScheduleLocked")

        // EVIDENCE: AlarmReceiver#1 is still inside withTimeoutOrNull(8_000L) IPC, yet wl.isHeld == false
        assertFalse(wl.isHeld)
    }

    @Test
    fun scenario2_staleFinallyAfterForceReleaseAll_dropsNewGenerationLiveBpmWakeLock() {
        var clockMs = 20_000L
        val wl = FakeNonRefCountedWakeLock("aegis:wear_live_bpm_poll", 5_000L) { clockMs }
        val liveLock = UnchangedWearLiveBpmWakeLockModel(wl)

        // t=20000ms: Old session POLL_LIVE_BPM#1 acquires (AegisWearCommandListenerService.kt:36)
        liveLock.acquireBounded("OldSession_POLL_LIVE_BPM#1")
        assertEquals(1, liveLock.activeHoldCount)
        assertTrue(wl.isHeld)

        // t=20050ms: RESET_PATIENT_BINDING runs in commandMutex -> forceReleaseAll() (WearSensorRuntime.kt:818)
        clockMs = 20_050L
        liveLock.forceReleaseAll("RESET_PATIENT_BINDING")
        assertEquals(0, liveLock.activeHoldCount)
        assertFalse(wl.isHeld)

        // t=20100ms: New session POLL_LIVE_BPM#2 acquires WakeLock
        clockMs = 20_100L
        liveLock.acquireBounded("NewSession_POLL_LIVE_BPM#2")
        assertEquals(1, liveLock.activeHoldCount)
        assertTrue(wl.isHeld)

        // t=20120ms: OldSession_POLL_LIVE_BPM#1 exits its finally block -> WearLiveBpmWakeLock.release() (WearSensorRuntime.kt:696)
        clockMs = 20_120L
        liveLock.release("OldSession_POLL_LIVE_BPM#1_stale_finally")

        // EVIDENCE (Scenario 2): Stale generation's finally decremented new session's count (1 -> 0) and released WakeLock!
        assertEquals(0, liveLock.activeHoldCount)
        assertFalse("Stale finally dropped active new-generation WakeLock", wl.isHeld)
    }

    @Test
    fun scenario3_stopHrMonitoringUnmatchedRelease_corruptsLiveBpmHoldCount() {
        var clockMs = 30_000L
        val wl = FakeNonRefCountedWakeLock("aegis:wear_live_bpm_poll", 5_000L) { clockMs }
        val liveLock = UnchangedWearLiveBpmWakeLockModel(wl)

        // t=30000ms: POLL_LIVE_BPM arrives (AegisWearCommandListenerService.kt:36) -> count=1
        liveLock.acquireBounded("POLL_LIVE_BPM#1")
        assertEquals(1, liveLock.activeHoldCount)
        assertTrue(wl.isHeld)

        // t=30020ms: STOP_HR_MONITORING runs (did NOT call acquireBounded!) -> calls WearLiveBpmWakeLock.release() (WearSensorRuntime.kt:895)
        clockMs = 30_020L
        liveLock.release("STOP_HR_MONITORING_unmatched_release")

        // EVIDENCE (Scenario 3): Unmatched release dropped count 1 -> 0 and released WakeLock while POLL_LIVE_BPM#1 is still pending!
        assertEquals(0, liveLock.activeHoldCount)
        assertFalse("STOP_HR_MONITORING unmatched release dropped pending POLL_LIVE_BPM WakeLock", wl.isHeld)
    }
}
