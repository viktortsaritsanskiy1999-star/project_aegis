package com.hai.aegis.wear

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.PowerManager
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONObject

/**
 * HR-02B Hypothesis C: Receives scheduled Phone AlarmManager wakeups (even when both Phone and
 * Watch screens are OFF) and dispatches an ephemeral `FLUSH_HR` command to the paired Watch
 * over Wear OS Data Layer `MessageClient` under a strictly bounded (`<= 12s`) PARTIAL_WAKE_LOCK.
 */
class PhoneWatchFlushAlarmReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != PhoneWatchFlushScheduler.ACTION_PHONE_TRIGGER_WATCH_FLUSH) return

        val appCtx = context.applicationContext
        if (!PhoneWatchFlushScheduler.isActive(appCtx)) {
            PhoneWatchFlushScheduler.cancelSchedule(appCtx)
            return
        }

        val scheduledAtUtcMs = intent.getLongExtra(PhoneWatchFlushScheduler.EXTRA_SCHEDULED_AT_UTC_MS, 0L)
            .takeIf { it > 0L }
        val wasExact = intent.getBooleanExtra(PhoneWatchFlushScheduler.EXTRA_WAS_EXACT_ALARM, false)
        val cadenceSec = PhoneWatchFlushScheduler.getCadenceSeconds(appCtx)
        val triggeredAtUtcMs = System.currentTimeMillis()
        val pm = appCtx.getSystemService(Context.POWER_SERVICE) as? PowerManager
        val phoneScreenInteractive = pm?.isInteractive ?: false
        val phoneCanExact = PhoneWatchFlushScheduler.canScheduleExactAlarms(appCtx)
        val phoneIgnoringBattery = PhoneWatchFlushScheduler.isIgnoringBatteryOptimizations(appCtx)

        val pendingResult = goAsync()
        PhoneWatchFlushScheduler.acquireBoundedWakeLock(appCtx)

        receiverScope.launch {
            try {
                val triggerSource = if (wasExact) "phone_datalayer_exact" else "phone_datalayer_inexact"
                val extra = JSONObject().apply {
                    if (scheduledAtUtcMs != null) {
                        put("scheduled_at_utc_ms", scheduledAtUtcMs)
                    }
                    put("phone_triggered_at_utc_ms", triggeredAtUtcMs)
                    put("phone_trigger_source", triggerSource)
                    put("phone_can_schedule_exact_alarms", phoneCanExact)
                    put("phone_ignoring_battery_optimizations", phoneIgnoringBattery)
                    put("phone_screen_interactive", phoneScreenInteractive)
                }

                val sendRes = withTimeoutOrNull(8_000L) {
                    WearDataLayerClient.sendCommand(
                        context = appCtx,
                        commandType = "FLUSH_HR",
                        cadenceSeconds = cadenceSec,
                        ttlSeconds = 60,
                        extraPayload = extra,
                    )
                }
                val delayMs = scheduledAtUtcMs?.let { (triggeredAtUtcMs - it).coerceAtLeast(0L) }
                Log.i(
                    TAG,
                    "Dispatched Phone->Watch FLUSH_HR (cadence=${cadenceSec}s, source=$triggerSource, " +
                        "phoneDelayMs=$delayMs, phoneInteractive=$phoneScreenInteractive, " +
                        "sent=${sendRes?.get("sentViaMessage")})",
                )
            } catch (t: Throwable) {
                Log.w(TAG, "Phone->Watch FLUSH_HR dispatch failed: ${t.message}")
            } finally {
                if (PhoneWatchFlushScheduler.isActive(appCtx)) {
                    PhoneWatchFlushScheduler.scheduleNextAfterTrigger(appCtx, cadenceSec)
                }
                PhoneWatchFlushScheduler.releaseBoundedWakeLock()
                runCatching { pendingResult.finish() }
            }
        }
    }

    companion object {
        private const val TAG = "AegisPhoneFlushRx"
        private val receiverScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    }
}
