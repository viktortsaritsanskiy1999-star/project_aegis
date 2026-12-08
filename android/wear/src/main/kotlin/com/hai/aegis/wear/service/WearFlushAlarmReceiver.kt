package com.hai.aegis.wear.service

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.PowerManager
import android.util.Log
import androidx.core.content.ContextCompat

import com.hai.aegis.wear.transport.WearTelemetryQueueStore

/**
 * HR-02 / HR-02B AlarmManager receiver for scheduled Samsung Health Sensor SDK
 * batch flush wakeups (`300s` normal, `60s` workout, `120s/300s` recovery, `30s` mode2).
 *
 * HR-02B fixes:
 * - Acquires bounded handoff `PARTIAL_WAKE_LOCK` (`<= 15s`) BEFORE `startForegroundService()`
 *   so the Wear OS AP CPU cannot re-suspend between `onReceive()` returning and FGS starting.
 * - Captures exact `screenInteractiveAtTrigger` and `triggerSource` (`alarm_exact` vs `alarm_inexact`)
 *   at the instant the alarm fires for truthful physical verification.
 * - Immediately releases the handoff WakeLock if `startForegroundService()` fails.
 * HR-03A (G-14):
 * - Strictly checks `isHrDesiredActive()` and `boundPatientHash` BEFORE acquiring WakeLock or
 *   starting FGS so a stale alarm can NEVER start health FGS or HR monitoring while gated OFF.
 */
class WearFlushAlarmReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != ACTION_ALARM_FLUSH) return
        val store = WearTelemetryQueueStore(context.applicationContext)
        if (!store.isHrDesiredActive() || store.getBoundPatientHash().isNullOrBlank()) {
            Log.i(TAG, "Ignoring scheduled flush alarm because monitoring is inactive or unbound")
            WearSensorForegroundService.cancelScheduledFlushAlarmDirect(context.applicationContext)
            return
        }
        val scheduledAtUtcMs = intent.getLongExtra(EXTRA_SCHEDULED_AT_UTC_MS, 0L)
        val wasExactScheduled = intent.getBooleanExtra(EXTRA_WAS_EXACT_ALARM, false)
        val explicitTriggerSource = intent.getStringExtra(EXTRA_TRIGGER_SOURCE)?.takeIf { it.isNotBlank() }
        val triggerSource = explicitTriggerSource ?: if (wasExactScheduled) "alarm_exact" else "alarm_inexact"
        val pm = context.applicationContext.getSystemService(Context.POWER_SERVICE) as? PowerManager
        val screenInteractiveAtTrigger = pm?.isInteractive ?: false

        // Acquire bounded handoff WakeLock BEFORE starting FGS so CPU stays awake through handoff.
        val alarmGen = WearFlushWakeLockHandoff.acquireAlarmFgsBounded(context)

        val serviceIntent = Intent(context, WearSensorForegroundService::class.java).apply {
            action = WearSensorForegroundService.ACTION_SCHEDULED_FLUSH
            putExtra(WearSensorForegroundService.EXTRA_SCHEDULED_AT_UTC_MS, scheduledAtUtcMs)
            putExtra(WearSensorForegroundService.EXTRA_TRIGGER_SOURCE, triggerSource)
            putExtra(WearSensorForegroundService.EXTRA_SCREEN_INTERACTIVE_AT_TRIGGER, screenInteractiveAtTrigger)
        }
        try {
            ContextCompat.startForegroundService(context, serviceIntent)
        } catch (t: Throwable) {
            WearFlushWakeLockHandoff.releaseAlarmFgs(expectedGeneration = alarmGen)
            Log.w(TAG, "Unable to deliver scheduled flush alarm to FGS: ${t.message}")
        }
    }

    companion object {
        private const val TAG = "AegisWearFlushAlarm"
        const val ACTION_ALARM_FLUSH = "com.hai.aegis.wear.action.ALARM_FLUSH"
        const val EXTRA_SCHEDULED_AT_UTC_MS = "scheduled_at_utc_ms"
        const val EXTRA_WAS_EXACT_ALARM = "was_exact_alarm"
        const val EXTRA_TRIGGER_SOURCE = "trigger_source"
    }
}
