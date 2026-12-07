package com.hai.aegis.samsungdata

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import com.hai.aegis.health.HealthMetricsSyncWorker
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch

/**
 * HR-04 Phase 2 — Strictly Debug-Only ADB Broadcast Trigger (declared ONLY in `src/debug`).
 *
 * Examples:
 *   adb shell am broadcast -a com.hai.aegis.debug.RUN_DATA_SDK_PILOT -n com.hai.aegis/.samsungdata.SamsungHealthDataPilotReceiver --es action snapshot --ei lookback_days 7
 *   adb shell am broadcast -a com.hai.aegis.debug.RUN_DATA_SDK_PILOT -n com.hai.aegis/.samsungdata.SamsungHealthDataPilotReceiver --es action schedule_bg_worker --ei delay_sec 25
 */
class SamsungHealthDataPilotReceiver : BroadcastReceiver() {
    companion object {
        private const val TAG = "AegisHr04PilotRcv"
        const val ACTION_RUN_PILOT = "com.hai.aegis.debug.RUN_DATA_SDK_PILOT"
        const val EXTRA_ACTION = "action"
        const val EXTRA_LOOKBACK_DAYS = "lookback_days"
        const val EXTRA_DELAY_SEC = "delay_sec"
    }

    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != ACTION_RUN_PILOT) return
        val action = intent.getStringExtra(EXTRA_ACTION)?.lowercase()?.trim().orEmpty()
        val lookbackDays = intent.getIntExtra(
            EXTRA_LOOKBACK_DAYS,
            SamsungHealthDataPilotConfig.DEFAULT_LOOKBACK_DAYS,
        ).coerceIn(1, 30)

        when (action) {
            "run_prod_worker" -> {
                val delaySec = intent.getIntExtra(EXTRA_DELAY_SEC, 0).toLong()
                HealthMetricsSyncWorker.enqueueControlledOneShot(
                    context = context.applicationContext,
                    delaySeconds = delaySec,
                )
                Log.i(TAG, "Triggered production HealthMetricsSyncWorker delaySec=$delaySec")
            }
            "schedule_bg_worker" -> {
                val delaySec = intent.getIntExtra(EXTRA_DELAY_SEC, 25).toLong()
                SamsungHealthDataPilotWorker.scheduleOneShot(
                    context = context.applicationContext,
                    delaySeconds = delaySec,
                    lookbackDays = lookbackDays,
                )
            }
            "snapshot", "env_check" -> {
                val pending = goAsync()
                CoroutineScope(SupervisorJob() + Dispatchers.IO).launch {
                    try {
                        SamsungHealthDataPilotInspector.runDiagnosticSnapshot(
                            context = context.applicationContext,
                            lookbackDays = lookbackDays,
                            triggerMode = "adb_broadcast_$action",
                            outputFileName = SamsungHealthDataPilotInspector.FOREGROUND_REPORT_FILE,
                        )
                    } catch (t: Throwable) {
                        Log.e(TAG, "Pilot broadcast '$action' failed: ${t::class.java.simpleName}: ${t.message}")
                    } finally {
                        pending.finish()
                    }
                }
            }
            else -> Log.w(TAG, "Unknown HR-04 pilot broadcast action='$action'")
        }
    }
}
