package com.hai.aegis.wear.sensor

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.withTimeoutOrNull

/**
 * Aggregated technical validation metrics emitted once per Samsung SDK `onDataReceived()` callback
 * (never one log line per individual measurement).
 */
data class HeartRateCallbackMetrics(
    val rawCount: Int,
    val invalidCount: Int,
    val validCount: Int,
    val callbackReceivedAtUtcMs: Long,
)

/**
 * Result of a single Samsung SDK `flush()` cycle observed by [WearSdkFlushCoordinator].
 */
data class SdkFlushCycleOutcome(
    val flushCycleId: String,
    val flushAccepted: Boolean,
    val completedBySdk: Boolean,
    val timedOut: Boolean,
    val cancelledByStop: Boolean,
    val flushRequestedAtUtcMs: Long,
    val firstDataCallbackAtUtcMs: Long?,
    val completedAtUtcMs: Long,
    val callbackCount: Int,
    val sdkRawCount: Int,
    val sdkInvalidCount: Int,
    val sdkValidCount: Int,
) {
    /**
     * Delay from `flush()` invocation to the FIRST `onDataReceived()` callback (or `onFlushCompleted()`
     * when the hardware buffer was empty), matching HR-02 diagnostic semantics.
     */
    val sdkCallbackDelayMs: Long?
        get() = when {
            !flushAccepted -> null
            firstDataCallbackAtUtcMs != null -> (firstDataCallbackAtUtcMs - flushRequestedAtUtcMs).coerceAtLeast(0L)
            completedBySdk -> (completedAtUtcMs - flushRequestedAtUtcMs).coerceAtLeast(0L)
            else -> null
        }

    /**
     * Total delay from `flush()` invocation until `onFlushCompleted()` (or null on timeout/rejection).
     */
    val sdkFlushCompletedDelayMs: Long?
        get() = if (flushAccepted && completedBySdk) {
            (completedAtUtcMs - flushRequestedAtUtcMs).coerceAtLeast(0L)
        } else {
            null
        }
}

/**
 * Resolution returned synchronously for each incoming `onDataReceived()` callback so
 * `WearSensorRuntime` can tag every record with the originating flush cycle ID and detect
 * late callbacks arriving right after a flush timeout.
 */
data class FlushCallbackRegistration(
    val flushCycleId: String?,
    val belongsToActiveFlush: Boolean,
    val isLateCallbackAfterTimeout: Boolean,
    val scheduledAtUtcMs: Long?,
    val actualAtUtcMs: Long?,
)

/**
 * Resolution returned for each incoming `onFlushCompleted()` callback.
 */
data class FlushCompletionSignal(
    val matchedActiveFlush: Boolean,
    val isLateCompletionAfterTimeout: Boolean,
    val flushCycleId: String?,
    val scheduledAtUtcMs: Long?,
    val actualAtUtcMs: Long?,
)

/**
 * Pure, deterministic coordinator for Samsung Health Sensor SDK v1.4.1 `HealthTracker.flush()`
 * multi-callback lifecycle.
 *
 * Verified against local `samsung-health-sensor-api-1.4.1.aar` (`com.samsung.android.service.health.tracking.j`):
 * - `onDataUpdated(List)` and `onFlushCompleted()` are synchronous Binder transactions.
 * - A single `flush()` can emit 0, 1, or multiple `onDataReceived()` callbacks (e.g., two chunks
 *   spaced 82 ms apart as observed physically on Galaxy Watch8 Classic) BEFORE `onFlushCompleted()`.
 *
 * Invariants:
 * 1. A flush cycle NEVER completes on `onDataReceived()`; it waits strictly for `onFlushCompleted()`,
 *    flush rejection (`flush() == false`), bounded timeout, or tracker stop.
 * 2. All callbacks belonging to the same flush share the exact same `flushCycleId`.
 * 3. Late callbacks / late `onFlushCompleted()` arriving within [lateCallbackWindowMs] after a
 *    timeout are tagged with the timed-out cycle and trigger a bounded follow-up drain so routine
 *    data is not stranded until the next 300s/600s cycle.
 * 4. Callers serialize overlapping flushes; if a new cycle begins while an older deferred somehow
 *    remained, the older one is safely finalized without leaking or stealing the new completion.
 */
class WearSdkFlushCoordinator(
    private val lateCallbackWindowMs: Long = DEFAULT_LATE_CALLBACK_WINDOW_MS,
) {
    private data class ActiveFlushState(
        val flushCycleId: String,
        val flushRequestedAtUtcMs: Long,
        val scheduledAtUtcMs: Long?,
        val actualAtUtcMs: Long?,
        val deferred: CompletableDeferred<SdkFlushCycleOutcome>,
        var firstDataCallbackAtUtcMs: Long? = null,
        var callbackCount: Int = 0,
        var sdkRawCount: Int = 0,
        var sdkInvalidCount: Int = 0,
        var sdkValidCount: Int = 0,
    )

    private data class RecentTimedOutCycle(
        val flushCycleId: String,
        val timedOutAtUtcMs: Long,
        val scheduledAtUtcMs: Long?,
        val actualAtUtcMs: Long?,
    )

    private val lock = Any()
    private var cycleSequence: Long = 0L
    private var activeFlush: ActiveFlushState? = null
    private var lastTerminalOutcome: SdkFlushCycleOutcome? = null
    private var recentTimedOut: RecentTimedOutCycle? = null

    fun hasActiveFlush(): Boolean = synchronized(lock) { activeFlush != null }

    fun activeFlushCycleId(): String? = synchronized(lock) { activeFlush?.flushCycleId }

    /**
     * Begins a flush cycle BEFORE invoking `tracker.flush()` so even synchronous/reentrant
     * Binder callbacks are guaranteed to bind to this cycle.
     */
    fun beginFlushCycle(
        flushRequestedAtUtcMs: Long,
        scheduledAtUtcMs: Long? = null,
        actualAtUtcMs: Long? = null,
    ): String = synchronized(lock) {
        // Defensive: finalize any stray prior active cycle so it never steals a future completion
        activeFlush?.let { prev ->
            prev.deferred.complete(
                SdkFlushCycleOutcome(
                    flushCycleId = prev.flushCycleId,
                    flushAccepted = true,
                    completedBySdk = false,
                    timedOut = true,
                    cancelledByStop = false,
                    flushRequestedAtUtcMs = prev.flushRequestedAtUtcMs,
                    firstDataCallbackAtUtcMs = prev.firstDataCallbackAtUtcMs,
                    completedAtUtcMs = flushRequestedAtUtcMs,
                    callbackCount = prev.callbackCount,
                    sdkRawCount = prev.sdkRawCount,
                    sdkInvalidCount = prev.sdkInvalidCount,
                    sdkValidCount = prev.sdkValidCount,
                )
            )
        }
        cycleSequence += 1L
        val cycleId = "fc_${cycleSequence}_$flushRequestedAtUtcMs"
        activeFlush = ActiveFlushState(
            flushCycleId = cycleId,
            flushRequestedAtUtcMs = flushRequestedAtUtcMs,
            scheduledAtUtcMs = scheduledAtUtcMs,
            actualAtUtcMs = actualAtUtcMs,
            deferred = CompletableDeferred(),
        )
        recentTimedOut = null
        cycleId
    }

    /**
     * Records whether `HealthTracker.flush()` accepted the request.
     * When `accepted == false`, immediately finishes the cycle without waiting for timeout.
     */
    fun onFlushInvocationResult(
        flushCycleId: String,
        accepted: Boolean,
        nowUtcMs: Long,
    ): SdkFlushCycleOutcome? = synchronized(lock) {
        val current = activeFlush ?: return@synchronized null
        if (current.flushCycleId != flushCycleId) return@synchronized null
        if (accepted) return@synchronized null

        activeFlush = null
        val outcome = SdkFlushCycleOutcome(
            flushCycleId = current.flushCycleId,
            flushAccepted = false,
            completedBySdk = false,
            timedOut = false,
            cancelledByStop = false,
            flushRequestedAtUtcMs = current.flushRequestedAtUtcMs,
            firstDataCallbackAtUtcMs = current.firstDataCallbackAtUtcMs,
            completedAtUtcMs = nowUtcMs,
            callbackCount = current.callbackCount,
            sdkRawCount = current.sdkRawCount,
            sdkInvalidCount = current.sdkInvalidCount,
            sdkValidCount = current.sdkValidCount,
        )
        lastTerminalOutcome = outcome
        current.deferred.complete(outcome)
        outcome
    }

    /**
     * Registers an incoming `onDataReceived()` batch.
     * NEVER completes the active flush deferred — waits strictly for [onFlushCompleted].
     */
    fun onDataBatchReceived(
        callbackReceivedAtUtcMs: Long,
        rawCount: Int,
        invalidCount: Int,
        validCount: Int,
    ): FlushCallbackRegistration = synchronized(lock) {
        val current = activeFlush
        if (current != null) {
            if (current.firstDataCallbackAtUtcMs == null) {
                current.firstDataCallbackAtUtcMs = callbackReceivedAtUtcMs
            }
            current.callbackCount += 1
            current.sdkRawCount += rawCount.coerceAtLeast(0)
            current.sdkInvalidCount += invalidCount.coerceAtLeast(0)
            current.sdkValidCount += validCount.coerceAtLeast(0)
            return@synchronized FlushCallbackRegistration(
                flushCycleId = current.flushCycleId,
                belongsToActiveFlush = true,
                isLateCallbackAfterTimeout = false,
                scheduledAtUtcMs = current.scheduledAtUtcMs,
                actualAtUtcMs = current.actualAtUtcMs,
            )
        }

        val timedOut = recentTimedOut
        if (timedOut != null &&
            (callbackReceivedAtUtcMs - timedOut.timedOutAtUtcMs) in 0L..lateCallbackWindowMs
        ) {
            return@synchronized FlushCallbackRegistration(
                flushCycleId = timedOut.flushCycleId,
                belongsToActiveFlush = false,
                isLateCallbackAfterTimeout = true,
                scheduledAtUtcMs = timedOut.scheduledAtUtcMs,
                actualAtUtcMs = timedOut.actualAtUtcMs,
            )
        }
        if (timedOut != null && (callbackReceivedAtUtcMs - timedOut.timedOutAtUtcMs) > lateCallbackWindowMs) {
            recentTimedOut = null
        }

        FlushCallbackRegistration(
            flushCycleId = null,
            belongsToActiveFlush = false,
            isLateCallbackAfterTimeout = false,
            scheduledAtUtcMs = null,
            actualAtUtcMs = null,
        )
    }

    /**
     * Completes the active flush cycle when Samsung SDK invokes `onFlushCompleted()`.
     * Must be called AFTER all preceding `onDataReceived()` callbacks have been processed
     * (guaranteed by WearSensorRuntime's single-threaded FIFO `hrDispatcher`).
     */
    fun onFlushCompleted(completedAtUtcMs: Long): FlushCompletionSignal = synchronized(lock) {
        val current = activeFlush
        if (current != null) {
            activeFlush = null
            val outcome = SdkFlushCycleOutcome(
                flushCycleId = current.flushCycleId,
                flushAccepted = true,
                completedBySdk = true,
                timedOut = false,
                cancelledByStop = false,
                flushRequestedAtUtcMs = current.flushRequestedAtUtcMs,
                firstDataCallbackAtUtcMs = current.firstDataCallbackAtUtcMs,
                completedAtUtcMs = completedAtUtcMs,
                callbackCount = current.callbackCount,
                sdkRawCount = current.sdkRawCount,
                sdkInvalidCount = current.sdkInvalidCount,
                sdkValidCount = current.sdkValidCount,
            )
            lastTerminalOutcome = outcome
            current.deferred.complete(outcome)
            return@synchronized FlushCompletionSignal(
                matchedActiveFlush = true,
                isLateCompletionAfterTimeout = false,
                flushCycleId = current.flushCycleId,
                scheduledAtUtcMs = current.scheduledAtUtcMs,
                actualAtUtcMs = current.actualAtUtcMs,
            )
        }

        val timedOut = recentTimedOut
        if (timedOut != null &&
            (completedAtUtcMs - timedOut.timedOutAtUtcMs) in 0L..lateCallbackWindowMs
        ) {
            recentTimedOut = null
            return@synchronized FlushCompletionSignal(
                matchedActiveFlush = false,
                isLateCompletionAfterTimeout = true,
                flushCycleId = timedOut.flushCycleId,
                scheduledAtUtcMs = timedOut.scheduledAtUtcMs,
                actualAtUtcMs = timedOut.actualAtUtcMs,
            )
        }

        FlushCompletionSignal(
            matchedActiveFlush = false,
            isLateCompletionAfterTimeout = false,
            flushCycleId = null,
            scheduledAtUtcMs = null,
            actualAtUtcMs = null,
        )
    }

    /**
     * Suspends until [onFlushCompleted], flush rejection, tracker stop, or [timeoutMs] expires.
     */
    @OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)
    suspend fun awaitFlushOutcome(
        flushCycleId: String,
        timeoutMs: Long,
        nowUtcMsProvider: () -> Long = { System.currentTimeMillis() },
    ): SdkFlushCycleOutcome {
        val (deferred, alreadyCompleted) = synchronized(lock) {
            val current = activeFlush
            when {
                current != null && current.flushCycleId == flushCycleId -> current.deferred to null
                lastTerminalOutcome?.flushCycleId == flushCycleId -> null to lastTerminalOutcome
                else -> null to null
            }
        }
        if (alreadyCompleted != null) return alreadyCompleted
        if (deferred == null) {
            val now = nowUtcMsProvider()
            return SdkFlushCycleOutcome(
                flushCycleId = flushCycleId,
                flushAccepted = false,
                completedBySdk = false,
                timedOut = false,
                cancelledByStop = false,
                flushRequestedAtUtcMs = now,
                firstDataCallbackAtUtcMs = null,
                completedAtUtcMs = now,
                callbackCount = 0,
                sdkRawCount = 0,
                sdkInvalidCount = 0,
                sdkValidCount = 0,
            )
        }
        val completed = withTimeoutOrNull(timeoutMs) { deferred.await() }
        if (completed != null) return completed

        return synchronized(lock) {
            // Check if completion raced right as timeout fired
            if (deferred.isCompleted) {
                return@synchronized deferred.getCompleted()
            }
            val current = activeFlush
            val now = nowUtcMsProvider()
            if (current != null && current.flushCycleId == flushCycleId) {
                activeFlush = null
                recentTimedOut = RecentTimedOutCycle(
                    flushCycleId = current.flushCycleId,
                    timedOutAtUtcMs = now,
                    scheduledAtUtcMs = current.scheduledAtUtcMs,
                    actualAtUtcMs = current.actualAtUtcMs,
                )
                val timeoutOutcome = SdkFlushCycleOutcome(
                    flushCycleId = current.flushCycleId,
                    flushAccepted = true,
                    completedBySdk = false,
                    timedOut = true,
                    cancelledByStop = false,
                    flushRequestedAtUtcMs = current.flushRequestedAtUtcMs,
                    firstDataCallbackAtUtcMs = current.firstDataCallbackAtUtcMs,
                    completedAtUtcMs = now,
                    callbackCount = current.callbackCount,
                    sdkRawCount = current.sdkRawCount,
                    sdkInvalidCount = current.sdkInvalidCount,
                    sdkValidCount = current.sdkValidCount,
                )
                lastTerminalOutcome = timeoutOutcome
                current.deferred.complete(timeoutOutcome)
                timeoutOutcome
            } else {
                SdkFlushCycleOutcome(
                    flushCycleId = flushCycleId,
                    flushAccepted = true,
                    completedBySdk = false,
                    timedOut = true,
                    cancelledByStop = false,
                    flushRequestedAtUtcMs = now,
                    firstDataCallbackAtUtcMs = null,
                    completedAtUtcMs = now,
                    callbackCount = 0,
                    sdkRawCount = 0,
                    sdkInvalidCount = 0,
                    sdkValidCount = 0,
                )
            }
        }
    }

    /**
     * Cancels any in-flight flush cleanly when the HR tracker stops, disconnects, or patient resets.
     */
    fun onTrackerStopped(nowUtcMs: Long = System.currentTimeMillis()) = synchronized(lock) {
        val current = activeFlush
        activeFlush = null
        recentTimedOut = null
        if (current != null && !current.deferred.isCompleted) {
            val stopOutcome = SdkFlushCycleOutcome(
                flushCycleId = current.flushCycleId,
                flushAccepted = true,
                completedBySdk = false,
                timedOut = false,
                cancelledByStop = true,
                flushRequestedAtUtcMs = current.flushRequestedAtUtcMs,
                firstDataCallbackAtUtcMs = current.firstDataCallbackAtUtcMs,
                completedAtUtcMs = nowUtcMs,
                callbackCount = current.callbackCount,
                sdkRawCount = current.sdkRawCount,
                sdkInvalidCount = current.sdkInvalidCount,
                sdkValidCount = current.sdkValidCount,
            )
            lastTerminalOutcome = stopOutcome
            current.deferred.complete(stopOutcome)
        }
    }

    companion object {
        const val DEFAULT_LATE_CALLBACK_WINDOW_MS = 10_000L
    }
}
