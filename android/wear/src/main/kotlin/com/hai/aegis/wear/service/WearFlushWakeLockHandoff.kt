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
 * Strictly bounded (`<= 15s`) process-scoped `PARTIAL_WAKE_LOCK` handoff from
 * [WearFlushAlarmReceiver.onReceive] -> [WearSensorForegroundService.executeScheduledFlushWithBoundedWakeLock].
 *
 * Guarantees:
 * - Zero AP suspend gap between alarm BroadcastReceiver returning and FGS coroutine starting.
 * - Never holds a continuous/unbounded WakeLock.
 * - Always released in `finally`, on `ACTION_STOP_MONITORING`, on `onDestroy()`, or on `startForegroundService` failure.
 * - Tracks exact WakeLock hold duration (`lastHeldMs`, `cumulativeHeldMs`, `acquisitions`) for honest battery budgeting.
 */
internal object WearFlushWakeLockHandoff {
    private const val WAKELOCK_TAG = "aegis:wear_scheduled_flush_handoff"
    const val MAX_HOLD_TIMEOUT_MS = 15_000L

    private val lock = Any()
    private var wakeLock: PowerManager.WakeLock? = null
    private var acquiredAtElapsedMs: Long = 0L
    private var lastHeldMs: Long = 0L
    private var cumulativeHeldMs: Long = 0L
    private var acquisitions: Long = 0L

    fun acquireBounded(context: Context, timeoutMs: Long = MAX_HOLD_TIMEOUT_MS) = synchronized(lock) {
        val pm = context.applicationContext.getSystemService(Context.POWER_SERVICE) as? PowerManager
            ?: return@synchronized
        val wl = wakeLock ?: pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKELOCK_TAG).apply {
            setReferenceCounted(false)
            wakeLock = this
        }
        val clampedTimeout = timeoutMs.coerceIn(1_000L, MAX_HOLD_TIMEOUT_MS)
        val nowElapsed = SystemClock.elapsedRealtime()
        if (!wl.isHeld) {
            acquiredAtElapsedMs = nowElapsed
            acquisitions += 1L
        }
        runCatching { wl.acquire(clampedTimeout) }
    }

    fun release(): Long = synchronized(lock) {
        val wl = wakeLock ?: return@synchronized 0L
        val nowElapsed = SystemClock.elapsedRealtime()
        var heldNow = 0L
        if (acquiredAtElapsedMs > 0L) {
            heldNow = (nowElapsed - acquiredAtElapsedMs).coerceIn(0L, MAX_HOLD_TIMEOUT_MS)
            lastHeldMs = heldNow
            cumulativeHeldMs += heldNow
            acquiredAtElapsedMs = 0L
        }
        runCatching {
            if (wl.isHeld) {
                wl.release()
            }
        }
        heldNow
    }

    fun snapshot(): WakeLockAccountingSnapshot = synchronized(lock) {
        val held = wakeLock?.isHeld == true
        val liveExtra = if (held && acquiredAtElapsedMs > 0L) {
            (SystemClock.elapsedRealtime() - acquiredAtElapsedMs).coerceIn(0L, MAX_HOLD_TIMEOUT_MS)
        } else {
            0L
        }
        WakeLockAccountingSnapshot(
            // Preserve the last completed full-cycle WakeLock hold (fall back to live elapsed
            // only on the very first acquisition before any completed release).
            lastHeldMs = if (lastHeldMs > 0L) lastHeldMs else liveExtra,
            cumulativeHeldMs = cumulativeHeldMs + liveExtra,
            acquisitions = acquisitions,
            currentlyHeld = held,
        )
    }

    fun resetForStop() {
        release()
    }
}

/**
 * HR-03: Dedicated strictly bounded (`<= 5s`) WakeLock for ephemeral foreground Workout UI
 * `POLL_LIVE_BPM` requests so they NEVER contend with or prematurely release the authoritative
 * scheduled-flush [WearFlushWakeLockHandoff].
 */
internal object WearLiveBpmWakeLock {
    private const val WAKELOCK_TAG = "aegis:wear_live_bpm_poll"
    const val MAX_HOLD_TIMEOUT_MS = 5_000L

    private val lock = Any()
    private var wakeLock: PowerManager.WakeLock? = null
    private var activeHoldCount: Int = 0

    fun acquireBounded(context: Context, timeoutMs: Long = MAX_HOLD_TIMEOUT_MS) = synchronized(lock) {
        val pm = context.applicationContext.getSystemService(Context.POWER_SERVICE) as? PowerManager
            ?: return@synchronized
        val wl = wakeLock ?: pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKELOCK_TAG).apply {
            setReferenceCounted(false)
            wakeLock = this
        }
        activeHoldCount += 1
        runCatching { wl.acquire(timeoutMs.coerceIn(1_000L, MAX_HOLD_TIMEOUT_MS)) }
    }

    fun release() = synchronized(lock) {
        if (activeHoldCount > 0) {
            activeHoldCount -= 1
        }
        if (activeHoldCount > 0) {
            return@synchronized
        }
        val wl = wakeLock ?: return@synchronized
        if (wl.isHeld) {
            runCatching { wl.release() }
        }
    }

    fun forceReleaseAll() = synchronized(lock) {
        activeHoldCount = 0
        val wl = wakeLock ?: return@synchronized
        if (wl.isHeld) {
            runCatching { wl.release() }
        }
    }
}
