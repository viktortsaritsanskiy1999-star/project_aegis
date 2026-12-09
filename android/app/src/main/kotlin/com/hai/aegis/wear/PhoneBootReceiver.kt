package com.hai.aegis.wear

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import com.hai.aegis.notifications.UserNotificationSyncWorker

/**
 * HR-03A Phone Reboot Recovery Receiver (G-10 / §5):
 *
 * After Phone reboot (or app update), Android wipes AlarmManager alarms (`PhoneWatchFlushScheduler`).
 * Rather than blindly re-arming `FLUSH_HR` from stale local preferences (which could re-activate a
 * completed cycle or revoked patient binding, or arbitrarily reset Workout/Recovery/Mode 2 to Normal),
 * this receiver strictly verifies a non-null encrypted session binding and enqueues
 * [PhoneDirectiveSyncWorker] (WorkManager) to query live authoritative Backend state.
 */
class PhoneBootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        if (action != Intent.ACTION_BOOT_COMPLETED && action != Intent.ACTION_MY_PACKAGE_REPLACED) {
            return
        }
        val appContext = context.applicationContext
        val session = WearRelayStorage.readSessionBinding(appContext)
        if (session == null ||
            session.apiBaseUrl.isBlank() ||
            session.accessToken.isBlank() ||
            session.cycleId.isBlank()
        ) {
            Log.i(TAG, "Boot/update ($action): no complete patient relay session; staying idle")
            PhoneWatchFlushScheduler.cancelSchedule(appContext)
            return
        }
        Log.i(TAG, "Boot/update ($action): clearing directive cache, restoring pending queues, and fetching authoritative Backend directive")
        WearRelayStorage.clearLastAppliedDirectiveSignature(appContext)
        PhoneDirectiveSyncWorker.enqueueImmediateSync(
            context = appContext,
            reason = "phone_boot_$action",
            expectedCycleId = session.cycleId,
        )
        // NOTIF-01: One-shot network-constrained sync to recover any user notifications missed offline/during reboot.
        UserNotificationSyncWorker.enqueuePendingSync(appContext)
        // TECH-01A TASK B: Resume pending durable Wear upload queue if unuploaded batches survived reboot.
        val pendingUploads = WearRelayStorage.getPendingBackgroundUploadCount(appContext)
        if (pendingUploads > 0) {
            Log.i(TAG, "Boot/update ($action): re-enqueueing WearBackgroundUploadWorker for $pendingUploads pending record(s)")
            WearBackgroundUploadWorker.enqueue(appContext)
        }
        // TECH-01A TASK B (B-3): Resume any non-expired pending YES/NO workout confirmation replies,
        // supporting both `answered_is_workout` (`retry_pending`/`auth_retry_pending`) and
        // `pending_is_workout` (`submitting` interrupted by crash/reboot).
        val pendingReplies = WearRelayStorage.listPendingRetryWorkoutConfirmations(appContext)
        for (rec in pendingReplies) {
            val reqId = rec.optString("request_id", "").trim()
            val epId = rec.optString("episode_id", "").trim()
            val hasDecision = rec.has("answered_is_workout") || rec.has("pending_is_workout")
            if (reqId.isNotEmpty() && epId.isNotEmpty() && hasDecision) {
                val isWorkout = if (rec.has("answered_is_workout")) {
                    rec.optBoolean("answered_is_workout", false)
                } else {
                    rec.optBoolean("pending_is_workout", false)
                }
                val surface = rec.optString("answered_surface", "").ifBlank {
                    rec.optString("reply_surface", "phone_notification").ifBlank { "phone_notification" }
                }
                PhoneWorkoutReplyWorker.enqueue(
                    context = appContext,
                    requestId = reqId,
                    episodeId = epId,
                    isWorkout = isWorkout,
                    surface = surface,
                    expiresAtUtcMs = rec.optLong("expires_at_utc_ms", 0L),
                )
            }
        }
        // WEAR-UI-01 Final Remediation (#5): Resume pending Watch-initiated Workout Finish requests
        // (retry_pending, submitting interrupted by reboot, auth_retry_pending) scoped to bound patient & cycle.
        val pendingFinishes = WearRelayStorage.listPendingRetryWorkoutFinishes(appContext)
        for (fin in pendingFinishes) {
            val sid = fin.optString("session_id", "").trim()
            val cid = fin.optString("cycle_id", "").trim().ifBlank { session.cycleId }
            val idem = fin.optString("idempotency_key", "").trim().ifBlank { "wf_$sid" }
            if (sid.isNotEmpty() && cid == session.cycleId) {
                Log.i(TAG, "Boot/update ($action): re-enqueueing PhoneWorkoutFinishWorker for session=$sid")
                PhoneWorkoutFinishWorker.enqueue(
                    context = appContext,
                    sessionId = sid,
                    cycleId = cid,
                    idempotencyKey = idem,
                )
            }
        }
    }

    companion object {
        private const val TAG = "AegisPhoneBootReceiver"
    }
}
