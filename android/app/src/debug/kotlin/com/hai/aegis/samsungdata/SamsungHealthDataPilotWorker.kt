package com.hai.aegis.samsungdata

import android.content.Context
import android.util.Log
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import java.util.concurrent.TimeUnit

/**
 * HR-04 Phase 2 — Strictly Debug-Only OneTimeWorkRequest worker for verifying background
 * read-only access to Samsung Health Data SDK 1.1.0 while the phone is locked and Samsung Health
 * is closed (zero Backend upload, zero Health Connect modification, zero Samsung Health writes).
 */
class SamsungHealthDataPilotWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    companion object {
        private const val TAG = "AegisHr04DataPilotWkr"
        const val UNIQUE_WORK_NAME = "aegis_hr04_data_sdk_pilot_oneshot_v1"
        const val KEY_LOOKBACK_DAYS = "lookback_days"

        fun scheduleOneShot(
            context: Context,
            delaySeconds: Long = 20L,
            lookbackDays: Int = SamsungHealthDataPilotConfig.DEFAULT_LOOKBACK_DAYS,
        ) {
            val safeDelay = delaySeconds.coerceIn(0L, 600L)
            val safeLookback = lookbackDays.coerceIn(1, 30)
            val request = OneTimeWorkRequestBuilder<SamsungHealthDataPilotWorker>()
                .setInitialDelay(safeDelay, TimeUnit.SECONDS)
                .setInputData(workDataOf(KEY_LOOKBACK_DAYS to safeLookback))
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                UNIQUE_WORK_NAME,
                ExistingWorkPolicy.REPLACE,
                request,
            )
            Log.i(TAG, "Scheduled HR-04 debug background pilot worker delaySec=$safeDelay lookbackDays=$safeLookback")
        }
    }

    override suspend fun doWork(): Result {
        val lookbackDays = inputData.getInt(KEY_LOOKBACK_DAYS, SamsungHealthDataPilotConfig.DEFAULT_LOOKBACK_DAYS)
        return try {
            SamsungHealthDataPilotInspector.runDiagnosticSnapshot(
                context = applicationContext,
                lookbackDays = lookbackDays,
                triggerMode = "background_oneshot_worker",
                outputFileName = SamsungHealthDataPilotInspector.BACKGROUND_REPORT_FILE,
            )
            Result.success()
        } catch (t: Throwable) {
            Log.e(TAG, "HR-04 debug background pilot worker error: ${t::class.java.simpleName}: ${t.message}")
            Result.failure()
        }
    }
}
