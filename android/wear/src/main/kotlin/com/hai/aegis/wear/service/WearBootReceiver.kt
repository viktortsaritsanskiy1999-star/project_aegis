package com.hai.aegis.wear.service

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

/**
 * TECH-01A Task B (Gap #1): Wear OS reboot & package-update recovery receiver.
 *
 * Strictly restores monitoring ONLY when Watch has a persisted authoritative Backend
 * authorization (`hrDesiredActive == true` and non-blank `boundPatientHash`).
 * Never bypasses HR-03A Standby or Android 15/16 FGS restrictions: if background FGS
 * start is blocked by OS policy, records `fgsRecoveryNeeded = true` so `MainActivity`
 * or the next eligible Data Layer launch recovers cleanly without deadlock.
 */
class WearBootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        if (action != Intent.ACTION_BOOT_COMPLETED &&
            action != Intent.ACTION_MY_PACKAGE_REPLACED
        ) {
            return
        }
        val appContext = context.applicationContext
        val runtime = WearSensorRuntime.getInstance(appContext)
        val result = runtime.handleBootOrPackageReplaced(action)
        Log.i(TAG, "Wear boot/package recovery ($action) -> $result")
    }

    companion object {
        private const val TAG = "AegisWearBootReceiver"
    }
}
