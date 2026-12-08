package com.hai.aegis.wear.service

import android.content.Context
import android.os.PowerManager
import android.os.SystemClock

data class WakeLockAccountingSnapshot(
    val lastHeldMs: Long,
    val cumulativeHeldMs: Long,
    val acquisitions: Long,
    val currentlyHeld: Boolean,
)

/**
 * TECH-01A Remediation (TASK C): Pure-Kotlin production ownership state machine backing
 * [WearFlushWakeLockHandoff].
 *
 * Strictly separates the two Watch flush ownership channels while keeping hardware WakeLock
 * non-reference-counted (`setReferenceCounted(false)`) with hard bounded deadline `<= 15s`:
 * 1. `alarmFgsHeld` (idempotent handoff: `WearFlushAlarmReceiver` -> `WearSensorForegroundService`,
 *    where both acquire the same logical hold and `finally` releases once; generation-fenced
 *    against stale releases after `resetAlarmFgsForStop()`).
 * 2. `commandLeases` (`Map<leaseId, expiresAtElapsedMs>`): monotonic per-command tokens for
 *    concurrent Data Layer `FLUSH_HR` operations (`AegisWearCommandListenerService` -> `WearSensorRuntime`).
 *
 * Guarantees:
 * - No naive single-counter leak on alarm -> FGS double-acquire.
 * - Overlapping `FLUSH_HR#1` and `FLUSH_HR#2` (or Alarm/FGS + Phone `FLUSH_HR`) NEVER prematurely
 *   drop each other's hardware WakeLock or zero `lastWakeLockHeldMs`.
 * - Expired leases are automatically pruned; hardware WakeLock is released immediately when
 *   `!alarmFgsHeld && commandLeases.isEmpty()` (never permanent, never > 15s).
 */
internal class WearFlushWakeLockController(
    private val maxTimeoutMs: Long = WearFlushWakeLockHandoff.MAX_HOLD_TIMEOUT_MS,
    private val elapsedMsProvider: () -> Long = { SystemClock.elapsedRealtime() },
    private val acquireHardware: (timeoutMs: Long) -> Unit,
    private val releaseHardware: () -> Unit,
    private val isHardwareHeld: () -> Boolean,
) {
    private val lock = Any()
    private var alarmFgsHeld: Boolean = false
    private var alarmFgsExpiresAtMs: Long = 0L
    private var alarmFgsGeneration: Long = 0L
    private var nextLeaseId: Long = 1L
    private val commandLeases: MutableMap<Long, Long> = LinkedHashMap()

    private var acquiredAtElapsedMs: Long = 0L
    private var lastHeldMs: Long = 0L
    private var cumulativeHeldMs: Long = 0L
    private var acquisitions: Long = 0L

    private fun pruneExpiredLocked(nowElapsed: Long) {
        if (alarmFgsHeld && alarmFgsExpiresAtMs <= nowElapsed) {
            alarmFgsHeld = false
            alarmFgsExpiresAtMs = 0L
        }
        val iter = commandLeases.entries.iterator()
        while (iter.hasNext()) {
            if (iter.next().value <= nowElapsed) {
                iter.remove()
            }
        }
        if (!alarmFgsHeld && commandLeases.isEmpty() && acquiredAtElapsedMs > 0L) {
            val heldNow = (nowElapsed - acquiredAtElapsedMs).coerceIn(0L, maxTimeoutMs)
            lastHeldMs = heldNow
            cumulativeHeldMs += heldNow
            acquiredAtElapsedMs = 0L
        }
    }

    private fun maxRemainingDeadlineLocked(nowElapsed: Long): Long {
        var maxExpiry = if (alarmFgsHeld) alarmFgsExpiresAtMs else 0L
        for (exp in commandLeases.values) {
            if (exp > maxExpiry) maxExpiry = exp
        }
        return (maxExpiry - nowElapsed).coerceIn(1_000L, maxTimeoutMs)
    }

    fun acquireAlarmFgs(timeoutMs: Long = maxTimeoutMs): Long = synchronized(lock) {
        val nowElapsed = elapsedMsProvider()
        pruneExpiredLocked(nowElapsed)
        val clamped = timeoutMs.coerceIn(1_000L, maxTimeoutMs)
        val wasAnyHeld = alarmFgsHeld || commandLeases.isNotEmpty()
        alarmFgsHeld = true
        alarmFgsExpiresAtMs = maxOf(alarmFgsExpiresAtMs, nowElapsed + clamped)
        if (!wasAnyHeld || !isHardwareHeld()) {
            acquiredAtElapsedMs = nowElapsed
            acquisitions += 1L
        }
        acquireHardware(maxRemainingDeadlineLocked(nowElapsed))
        alarmFgsGeneration
    }

    fun releaseAlarmFgs(expectedGeneration: Long? = null): Long = synchronized(lock) {
        val nowElapsed = elapsedMsProvider()
        pruneExpiredLocked(nowElapsed)
        if (expectedGeneration != null && expectedGeneration != alarmFgsGeneration) {
            return@synchronized 0L
        }
        if (!alarmFgsHeld) {
            return@synchronized 0L
        }
        alarmFgsHeld = false
        alarmFgsExpiresAtMs = 0L
        releaseHardwareIfIdleLocked(nowElapsed)
    }

    fun resetAlarmFgsForStop(): Long = synchronized(lock) {
        val nowElapsed = elapsedMsProvider()
        pruneExpiredLocked(nowElapsed)
        alarmFgsGeneration += 1L
        alarmFgsHeld = false
        alarmFgsExpiresAtMs = 0L
        releaseHardwareIfIdleLocked(nowElapsed)
    }

    fun acquireCommandLease(timeoutMs: Long = maxTimeoutMs): Long = synchronized(lock) {
        val nowElapsed = elapsedMsProvider()
        pruneExpiredLocked(nowElapsed)
        val clamped = timeoutMs.coerceIn(1_000L, maxTimeoutMs)
        val wasAnyHeld = alarmFgsHeld || commandLeases.isNotEmpty()
        val leaseId = nextLeaseId++
        commandLeases[leaseId] = nowElapsed + clamped
        if (!wasAnyHeld || !isHardwareHeld()) {
            acquiredAtElapsedMs = nowElapsed
            acquisitions += 1L
        }
        acquireHardware(maxRemainingDeadlineLocked(nowElapsed))
        leaseId
    }

    fun releaseCommandLease(leaseId: Long): Long = synchronized(lock) {
        val nowElapsed = elapsedMsProvider()
        pruneExpiredLocked(nowElapsed)
        if (leaseId <= 0L || commandLeases.remove(leaseId) == null) {
            return@synchronized 0L
        }
        releaseHardwareIfIdleLocked(nowElapsed)
    }

    private fun releaseHardwareIfIdleLocked(nowElapsed: Long): Long {
        if (alarmFgsHeld || commandLeases.isNotEmpty()) {
            // Another active flush operation still owns the WakeLock -> keep held!
            return 0L
        }
        var heldNow = 0L
        if (acquiredAtElapsedMs > 0L) {
            heldNow = (nowElapsed - acquiredAtElapsedMs).coerceIn(0L, maxTimeoutMs)
            lastHeldMs = heldNow
            cumulativeHeldMs += heldNow
            acquiredAtElapsedMs = 0L
        }
        if (isHardwareHeld()) {
            releaseHardware()
        }
        return heldNow
    }

    fun snapshot(): WakeLockAccountingSnapshot = synchronized(lock) {
        val nowElapsed = elapsedMsProvider()
        pruneExpiredLocked(nowElapsed)
        val held = (alarmFgsHeld || commandLeases.isNotEmpty()) && isHardwareHeld()
        val liveExtra = if (held && acquiredAtElapsedMs > 0L) {
            (nowElapsed - acquiredAtElapsedMs).coerceIn(0L, maxTimeoutMs)
        } else {
            0L
        }
        WakeLockAccountingSnapshot(
            lastHeldMs = if (lastHeldMs > 0L) lastHeldMs else liveExtra,
            cumulativeHeldMs = cumulativeHeldMs + liveExtra,
            acquisitions = acquisitions,
            currentlyHeld = held,
        )
    }

    fun activeOwnerCountForDiagnostics(): Int = synchronized(lock) {
        pruneExpiredLocked(elapsedMsProvider())
        (if (alarmFgsHeld) 1 else 0) + commandLeases.size
    }
}

/**
 * TECH-01A Remediation (TASK C): Pure-Kotlin tokenized lease controller backing [WearLiveBpmWakeLock].
 * Every `POLL_LIVE_BPM` acquires a monotonic `leaseId` and releases ONLY its own `leaseId`,
 * preventing stale `finally` blocks after `forceReleaseAll()` or unmatched calls from dropping
 * another live holder's WakeLock.
 */
internal class WearTokenizedWakeLockController(
    private val maxTimeoutMs: Long = WearLiveBpmWakeLock.MAX_HOLD_TIMEOUT_MS,
    private val elapsedMsProvider: () -> Long = { SystemClock.elapsedRealtime() },
    private val acquireHardware: (timeoutMs: Long) -> Unit,
    private val releaseHardware: () -> Unit,
    private val isHardwareHeld: () -> Boolean,
) {
    private val lock = Any()
    private var nextLeaseId: Long = 1L
    private val activeLeases: MutableMap<Long, Long> = LinkedHashMap()

    private fun pruneExpiredLocked(nowElapsed: Long) {
        val iter = activeLeases.entries.iterator()
        while (iter.hasNext()) {
            if (iter.next().value <= nowElapsed) {
                iter.remove()
            }
        }
    }

    fun acquireLease(timeoutMs: Long = maxTimeoutMs): Long = synchronized(lock) {
        val nowElapsed = elapsedMsProvider()
        pruneExpiredLocked(nowElapsed)
        val clamped = timeoutMs.coerceIn(1_000L, maxTimeoutMs)
        val leaseId = nextLeaseId++
        activeLeases[leaseId] = nowElapsed + clamped
        val maxRemaining = activeLeases.values.maxOf { it - nowElapsed }.coerceIn(1_000L, maxTimeoutMs)
        acquireHardware(maxRemaining)
        leaseId
    }

    fun releaseLease(leaseId: Long): Boolean = synchronized(lock) {
        val nowElapsed = elapsedMsProvider()
        pruneExpiredLocked(nowElapsed)
        if (leaseId <= 0L || activeLeases.remove(leaseId) == null) {
            return@synchronized false
        }
        if (activeLeases.isEmpty() && isHardwareHeld()) {
            releaseHardware()
        }
        true
    }

    fun forceReleaseAll() = synchronized(lock) {
        activeLeases.clear()
        if (isHardwareHeld()) {
            releaseHardware()
        }
    }

    fun activeLeaseCount(): Int = synchronized(lock) {
        pruneExpiredLocked(elapsedMsProvider())
        activeLeases.size
    }
}

/**
 * Strictly bounded (`<= 15s`) process-scoped `PARTIAL_WAKE_LOCK` handoff shared safely between
 * [WearFlushAlarmReceiver] -> [WearSensorForegroundService] (idempotent alarm/FGS channel)
 * and Data Layer `FLUSH_HR` commands (per-command lease tokens).
 */
internal object WearFlushWakeLockHandoff {
    private const val WAKELOCK_TAG = "aegis:wear_scheduled_flush_handoff"
    const val MAX_HOLD_TIMEOUT_MS = 15_000L

    private val hwLock = Any()
    @Volatile
    private var wakeLock: PowerManager.WakeLock? = null

    private fun ensureWakeLock(context: Context): PowerManager.WakeLock? = synchronized(hwLock) {
        wakeLock ?: run {
            val pm = context.applicationContext.getSystemService(Context.POWER_SERVICE) as? PowerManager
                ?: return@run null
            pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKELOCK_TAG).apply {
                setReferenceCounted(false)
                wakeLock = this
            }
        }
    }

    private val controller = WearFlushWakeLockController(
        maxTimeoutMs = MAX_HOLD_TIMEOUT_MS,
        acquireHardware = { timeoutMs ->
            val wl = wakeLock ?: return@WearFlushWakeLockController
            runCatching { wl.acquire(timeoutMs) }
        },
        releaseHardware = {
            val wl = wakeLock ?: return@WearFlushWakeLockController
            runCatching { if (wl.isHeld) wl.release() }
        },
        isHardwareHeld = { wakeLock?.isHeld == true },
    )

    fun acquireAlarmFgsBounded(context: Context, timeoutMs: Long = MAX_HOLD_TIMEOUT_MS): Long {
        if (ensureWakeLock(context) == null) return 0L
        return controller.acquireAlarmFgs(timeoutMs)
    }

    fun releaseAlarmFgs(expectedGeneration: Long? = null): Long =
        controller.releaseAlarmFgs(expectedGeneration)

    fun acquireCommandLease(context: Context, timeoutMs: Long = MAX_HOLD_TIMEOUT_MS): Long {
        if (ensureWakeLock(context) == null) return 0L
        return controller.acquireCommandLease(timeoutMs)
    }

    fun releaseCommandLease(leaseId: Long): Long =
        controller.releaseCommandLease(leaseId)

    fun snapshot(): WakeLockAccountingSnapshot = controller.snapshot()

    fun resetAlarmFgsForStop(): Long = controller.resetAlarmFgsForStop()
}

/**
 * HR-03: Dedicated strictly bounded (`<= 5s`) tokenized WakeLock for ephemeral foreground Workout UI
 * `POLL_LIVE_BPM` requests so they NEVER contend with or prematurely release the authoritative
 * scheduled-flush [WearFlushWakeLockHandoff].
 */
internal object WearLiveBpmWakeLock {
    private const val WAKELOCK_TAG = "aegis:wear_live_bpm_poll"
    const val MAX_HOLD_TIMEOUT_MS = 5_000L

    private val hwLock = Any()
    @Volatile
    private var wakeLock: PowerManager.WakeLock? = null

    private fun ensureWakeLock(context: Context): PowerManager.WakeLock? = synchronized(hwLock) {
        wakeLock ?: run {
            val pm = context.applicationContext.getSystemService(Context.POWER_SERVICE) as? PowerManager
                ?: return@run null
            pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKELOCK_TAG).apply {
                setReferenceCounted(false)
                wakeLock = this
            }
        }
    }

    private val controller = WearTokenizedWakeLockController(
        maxTimeoutMs = MAX_HOLD_TIMEOUT_MS,
        acquireHardware = { timeoutMs ->
            val wl = wakeLock ?: return@WearTokenizedWakeLockController
            runCatching { wl.acquire(timeoutMs) }
        },
        releaseHardware = {
            val wl = wakeLock ?: return@WearTokenizedWakeLockController
            runCatching { if (wl.isHeld) wl.release() }
        },
        isHardwareHeld = { wakeLock?.isHeld == true },
    )

    fun acquireLease(context: Context, timeoutMs: Long = MAX_HOLD_TIMEOUT_MS): Long {
        if (ensureWakeLock(context) == null) return 0L
        return controller.acquireLease(timeoutMs)
    }

    fun releaseLease(leaseId: Long) {
        controller.releaseLease(leaseId)
    }

    fun forceReleaseAll() {
        controller.forceReleaseAll()
    }
}
