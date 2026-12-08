package com.hai.aegis.wear.service

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.withTimeoutOrNull

/**
 * TECH-01A Remediation (B-5 / R-B5a / R-B5b / R-B5c):
 * Production coordinator synchronizing actual `WearSensorForegroundService`
 * `startForeground(FOREGROUND_SERVICE_TYPE_HEALTH)` readiness with `WearSensorRuntime`
 * without holding `commandMutex` inside the Service (zero deadlock risk).
 *
 * Guarantees:
 * - Neither `SET_MONITORING_MODE` nor `resumePendingAuthorizedMonitoringFromForeground()`
 *   treats async `startForegroundService()` return as proof of FGS readiness.
 * - HR tracking and `"applied"` ACK execute ONLY after `onServiceEnteredForeground(launchGen)`
 *   confirms actual FGS entry for the active generation.
 * - Generation fencing prevents stale late success, failure, or stop callbacks from older
 *   launch attempts from clobbering a newer legitimate FGS or resurrecting monitoring after STOP/RESET.
 */
sealed class WearFgsStartResult {
    data object Ready : WearFgsStartResult()
    data class Failed(val reason: String) : WearFgsStartResult()
    data object CancelledByStopOrReset : WearFgsStartResult()
    data object SupersededByNewLaunch : WearFgsStartResult()
    data object ServiceStopped : WearFgsStartResult()
    data object TimedOut : WearFgsStartResult()
}

/**
 * Pure-Kotlin authoritative gate executed by `WearSensorForegroundService.onStartCommand()`
 * for `ACTION_START_MONITORING`. Foreground Service is NEVER the source of clinical authorization:
 * a stale or delayed Intent with `EXTRA_AUTO_START_HR = true` can NEVER re-enable `hrDesiredActive`
 * after `STOP_HR_MONITORING`, Standby, `RESET_PATIENT_BINDING`, or a NEO cycle switch.
 */
enum class WearFgsStartCommandDecision {
    START_AUTHORIZED,
    ABORT_UNBOUND,
    ABORT_NOT_DESIRED_OR_STANDBY,
    ABORT_STALE_GENERATION,
    ABORT_CYCLE_MISMATCH,
}

internal object WearFgsStartCommandPolicy {
    fun evaluate(
        hrDesiredActive: Boolean,
        boundPatientHash: String?,
        intentLaunchGeneration: Long,
        currentGeneration: Long,
        intentExpectedCycleId: String? = null,
        currentBoundCycleId: String? = null,
    ): WearFgsStartCommandDecision {
        if (boundPatientHash.isNullOrBlank()) {
            return WearFgsStartCommandDecision.ABORT_UNBOUND
        }
        if (!hrDesiredActive) {
            return WearFgsStartCommandDecision.ABORT_NOT_DESIRED_OR_STANDBY
        }
        if (intentLaunchGeneration > 0L && intentLaunchGeneration != currentGeneration) {
            return WearFgsStartCommandDecision.ABORT_STALE_GENERATION
        }
        val expectedCycle = intentExpectedCycleId?.trim()?.takeIf { it.isNotEmpty() }
        val actualCycle = currentBoundCycleId?.trim()?.takeIf { it.isNotEmpty() }
        if (expectedCycle != null && actualCycle != expectedCycle) {
            return WearFgsStartCommandDecision.ABORT_CYCLE_MISMATCH
        }
        return WearFgsStartCommandDecision.START_AUTHORIZED
    }

    /**
     * R-B5c (#5): A stale or superseded `ACTION_START_MONITORING` Intent arriving out-of-order
     * (potentially carrying a higher Android `startId`) MUST NOT call `stopSelf(startId)` when
     * a newer legitimate health FGS generation is already running.
     */
    fun shouldStopSelfOnRejectedStart(
        decision: WearFgsStartCommandDecision,
        isFgsCurrentlyRunning: Boolean,
    ): Boolean = when (decision) {
        WearFgsStartCommandDecision.START_AUTHORIZED -> false
        WearFgsStartCommandDecision.ABORT_UNBOUND,
        WearFgsStartCommandDecision.ABORT_NOT_DESIRED_OR_STANDBY,
        -> true
        WearFgsStartCommandDecision.ABORT_STALE_GENERATION,
        WearFgsStartCommandDecision.ABORT_CYCLE_MISMATCH,
        -> !isFgsCurrentlyRunning
    }
}

/**
 * R-B5c (#4): Generation-fenced stop gate executed by `WearSensorForegroundService.onStartCommand()`
 * for `ACTION_STOP_MONITORING`. A delayed `ACTION_STOP_MONITORING` from an older stop generation
 * MUST NOT tear down a newer authorized monitoring generation (e.g. rapid `STOP -> START` / NEO switch).
 */
internal object WearFgsStopCommandPolicy {
    fun shouldExecuteStop(
        intentStopGeneration: Long,
        currentGeneration: Long,
    ): Boolean {
        if (intentStopGeneration > 0L && intentStopGeneration != currentGeneration) {
            return false
        }
        return true
    }
}

internal class WearFgsReadinessCoordinator {
    private val lock = Any()
    private var serviceRunning: Boolean = false
    private var generation: Long = 0L
    private var pendingAttempt: Pair<Long, CompletableDeferred<WearFgsStartResult>>? = null

    fun isServiceRunning(): Boolean = synchronized(lock) { serviceRunning }

    fun currentGeneration(): Long = synchronized(lock) { generation }

    fun hasPendingLaunch(): Boolean = synchronized(lock) { pendingAttempt != null }

    fun beginLaunchAttempt(): Pair<Long, CompletableDeferred<WearFgsStartResult>> = synchronized(lock) {
        if (serviceRunning) {
            return@synchronized generation to CompletableDeferred<WearFgsStartResult>(WearFgsStartResult.Ready)
        }
        generation += 1L
        val gen = generation
        pendingAttempt?.second?.complete(WearFgsStartResult.SupersededByNewLaunch)
        val deferred = CompletableDeferred<WearFgsStartResult>()
        pendingAttempt = gen to deferred
        gen to deferred
    }

    /**
     * Marks actual `startForeground(FOREGROUND_SERVICE_TYPE_HEALTH)` entry.
     * Returns `false` and performs NO state mutation if [launchGeneration] belongs to a
     * stale/superseded attempt (e.g. delayed Intent after STOP/RESET or newer generation B).
     */
    fun onServiceEnteredForeground(launchGeneration: Long? = null): Boolean = synchronized(lock) {
        if (launchGeneration != null && launchGeneration > 0L && launchGeneration != generation) {
            return@synchronized false
        }
        serviceRunning = true
        val active = pendingAttempt
        if (active != null && (launchGeneration == null || launchGeneration <= 0L || active.first == launchGeneration)) {
            active.second.complete(WearFgsStartResult.Ready)
            pendingAttempt = null
        }
        true
    }

    /**
     * Records an async `startForeground()` or sync `startForegroundService()` failure.
     * Returns `false` and performs NO state mutation if [expectedGeneration] belongs to a
     * stale/superseded attempt (so late failure from generation A never breaks generation B).
     */
    fun onServiceStartFailed(reason: String, expectedGeneration: Long? = null): Boolean = synchronized(lock) {
        if (expectedGeneration != null && expectedGeneration > 0L && expectedGeneration != generation) {
            return@synchronized false
        }
        serviceRunning = false
        val active = pendingAttempt
        if (active != null && (expectedGeneration == null || expectedGeneration <= 0L || active.first == expectedGeneration)) {
            active.second.complete(WearFgsStartResult.Failed(reason.ifBlank { "fgs_start_failed" }))
            pendingAttempt = null
        }
        true
    }

    fun onServiceStoppedOrDestroyed(expectedGeneration: Long? = null): Boolean = synchronized(lock) {
        if (expectedGeneration != null && expectedGeneration != generation) {
            return@synchronized false
        }
        serviceRunning = false
        val active = pendingAttempt
        if (active != null) {
            active.second.complete(WearFgsStartResult.ServiceStopped)
            pendingAttempt = null
        }
        true
    }

    /**
     * R-B5b (#3) & R-B5c (#4): Advances generation, immediately marks `serviceRunning = false`
     * so a rapid subsequent valid `SET_MONITORING_MODE` never treats the stopping FGS as running,
     * cancels any pending launch with [WearFgsStartResult.CancelledByStopOrReset], and returns
     * the stop generation token to fence the async `ACTION_STOP_MONITORING` Intent.
     */
    fun onExplicitStopOrReset(): Long = synchronized(lock) {
        generation += 1L
        serviceRunning = false
        val active = pendingAttempt
        if (active != null) {
            active.second.complete(WearFgsStartResult.CancelledByStopOrReset)
            pendingAttempt = null
        }
        generation
    }

    suspend fun awaitReadiness(
        attempt: Pair<Long, CompletableDeferred<WearFgsStartResult>>,
        timeoutMs: Long = DEFAULT_READINESS_TIMEOUT_MS,
    ): WearFgsStartResult {
        val result = withTimeoutOrNull(timeoutMs.coerceAtLeast(100L)) {
            attempt.second.await()
        }
        if (result != null) return result
        synchronized(lock) {
            if (pendingAttempt?.first == attempt.first) {
                pendingAttempt = null
            }
            if (serviceRunning && generation == attempt.first) return WearFgsStartResult.Ready
        }
        return WearFgsStartResult.TimedOut
    }

    companion object {
        const val DEFAULT_READINESS_TIMEOUT_MS = 3_000L
    }
}
