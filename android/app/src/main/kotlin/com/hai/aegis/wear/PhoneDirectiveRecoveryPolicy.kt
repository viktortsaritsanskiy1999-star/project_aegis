package com.hai.aegis.wear

/**
 * TECH-01A TASK B — Pure Kotlin recovery policies for Phone-side directive synchronization
 * and confirmed Watch directive application (zero Android dependencies -> 100% JVM testable).
 */
object PhoneDirectiveRetryPolicy {
    // Bounded deferred recovery delays (seconds) after initial rapid retries are exhausted:
    // 5m -> 15m -> 30m -> 60m (capped at 60m, requiring NetworkType.CONNECTED; zero busy-loop).
    private val DEFERRED_RECOVERY_DELAYS_SEC = longArrayOf(300L, 900L, 1800L, 3600L)
    const val RAPID_RETRY_LIMIT = 4

    sealed class RetryDecision {
        data object RapidWorkManagerRetry : RetryDecision()
        data class ScheduleDeferredRecovery(
            val delaySeconds: Long,
            val nextDeferredStep: Int,
        ) : RetryDecision()
    }

    fun normalizeDeferredReason(rawReason: String): String {
        var clean = rawReason.trim()
        while (clean.startsWith("deferred_recovery:")) {
            clean = clean.removePrefix("deferred_recovery:").trim()
        }
        val base = clean.ifBlank { "unspecified" }.take(80)
        return "deferred_recovery:$base"
    }

    /**
     * B-1: A worker running under `UNIQUE_DEFERRED_RECOVERY_WORK_NAME` MUST NOT call
     * `WorkManager.cancelUniqueWork(UNIQUE_DEFERRED_RECOVERY_WORK_NAME)` while executing,
     * because cancelling its own unique work name cancels its coroutine Job mid-directive!
     */
    fun shouldCancelDeferredRecoveryWork(isRunningAsDeferredRecovery: Boolean): Boolean =
        !isRunningAsDeferredRecovery

    fun shouldCancelAwaitingAthenaWork(isRunningAsAwaitingAthena: Boolean): Boolean =
        !isRunningAsAwaitingAthena

    fun decideOnRetryableFailure(
        runAttemptCount: Int,
        deferredRecoveryStep: Int,
    ): RetryDecision {
        if (runAttemptCount < RAPID_RETRY_LIMIT) {
            return RetryDecision.RapidWorkManagerRetry
        }
        val idx = deferredRecoveryStep.coerceIn(0, DEFERRED_RECOVERY_DELAYS_SEC.lastIndex)
        return RetryDecision.ScheduleDeferredRecovery(
            delaySeconds = DEFERRED_RECOVERY_DELAYS_SEC[idx],
            nextDeferredStep = (deferredRecoveryStep + 1).coerceAtMost(DEFERRED_RECOVERY_DELAYS_SEC.lastIndex),
        )
    }
}

/**
 * Pure confirmation state machine preventing Phone from caching a monitoring directive
 * signature before the Watch actually confirms execution (`ack.status == "applied"`).
 *
 * Prevents the TECH-01A `fgs_start_blocked` / unapplied directive deadlock:
 * - Dispatching `SET_MONITORING_MODE` / `STOP_HR_MONITORING` records pending `(commandId -> sig)`
 *   WITHOUT marking `confirmedSignature`.
 * - Only `ack.status == "applied"` for matching `commandId` promotes `confirmedSignature`.
 * - Non-applied ACKs (`fgs_start_blocked`, `rejected_*`, `error`) clear pending & confirmed state
 *   so subsequent reconnect/sync cycles re-deliver the directive.
 */
data class DirectiveDeliveryState(
    val confirmedSignature: String? = null,
    val pendingCommandId: String? = null,
    val pendingSignature: String? = null,
    val lastAckStatus: String? = null,
) {
    fun shouldDispatch(signature: String): Boolean {
        return confirmedSignature != signature
    }

    fun onDispatched(commandId: String?, signature: String): DirectiveDeliveryState {
        val cleanId = commandId?.trim().orEmpty()
        // B-4: Once a NEW signature (different from previously confirmedSignature) is dispatched,
        // invalidate the stale confirmedSignature immediately so a lost intermediate ACK can NEVER
        // suppress a subsequent revert transition (e.g., OFF -> ON [ACK lost] -> OFF or
        // Normal -> Workout [ACK lost] -> Normal).
        val nextConfirmed = if (confirmedSignature == signature) confirmedSignature else null
        return if (cleanId.isEmpty()) {
            copy(
                confirmedSignature = nextConfirmed,
                pendingCommandId = null,
                pendingSignature = null,
            )
        } else {
            copy(
                confirmedSignature = nextConfirmed,
                pendingCommandId = cleanId,
                pendingSignature = signature,
            )
        }
    }

    fun onWatchAck(
        commandId: String,
        commandType: String,
        status: String,
    ): DirectiveDeliveryState {
        val cleanType = commandType.trim().uppercase()
        if (cleanType != "SET_MONITORING_MODE" && cleanType != "STOP_HR_MONITORING") {
            return this
        }
        val cleanId = commandId.trim()
        val cleanStatus = status.trim().lowercase()
        val matchesPending = cleanId.isNotEmpty() && pendingCommandId == cleanId

        return when (cleanStatus) {
            "applied" -> {
                if (matchesPending && !pendingSignature.isNullOrBlank()) {
                    DirectiveDeliveryState(
                        confirmedSignature = pendingSignature,
                        pendingCommandId = null,
                        pendingSignature = null,
                        lastAckStatus = cleanStatus,
                    )
                } else {
                    copy(lastAckStatus = cleanStatus)
                }
            }
            "fgs_start_blocked", "error" -> {
                // Explicitly clear confirmed signature so Phone will retry once Watch can run FGS
                DirectiveDeliveryState(
                    confirmedSignature = null,
                    pendingCommandId = if (matchesPending) null else pendingCommandId,
                    pendingSignature = if (matchesPending) null else pendingSignature,
                    lastAckStatus = cleanStatus,
                )
            }
            else -> {
                if (cleanStatus.startsWith("rejected")) {
                    DirectiveDeliveryState(
                        confirmedSignature = null,
                        pendingCommandId = if (matchesPending) null else pendingCommandId,
                        pendingSignature = if (matchesPending) null else pendingSignature,
                        lastAckStatus = cleanStatus,
                    )
                } else {
                    copy(lastAckStatus = cleanStatus)
                }
            }
        }
    }
}
