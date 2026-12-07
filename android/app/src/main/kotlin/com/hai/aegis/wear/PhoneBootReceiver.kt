package com.hai.aegis.wear

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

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
        Log.i(TAG, "Boot/update ($action): clearing directive cache and fetching authoritative Backend directive")
        WearRelayStorage.clearLastAppliedDirectiveSignature(appContext)
        PhoneDirectiveSyncWorker.enqueueImmediateSync(
            context = appContext,
            reason = "phone_boot_$action",
            expectedCycleId = session.cycleId,
        )
    }

    companion object {
        private const val TAG = "AegisPhoneBootReceiver"
    }
}
