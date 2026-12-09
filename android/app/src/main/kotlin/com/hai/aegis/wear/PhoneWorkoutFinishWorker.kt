package com.hai.aegis.wear

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.Data
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters

/**
 * WEAR-UI-01 TASK B: WorkManager retry worker ensuring Watch-initiated WorkoutSession finish
 * requests survive transient Phone offline windows with strict single-flight deduplication
 * (`ExistingWorkPolicy.KEEP` + canonical `Idempotency-Key = wf_<sessionId>`).
 */
class PhoneWorkoutFinishWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val sessionId = inputData.getString(KEY_SESSION_ID)?.trim().orEmpty()
        val cycleId = inputData.getString(KEY_CYCLE_ID)?.trim()?.ifBlank { null }
        val idempotencyKey = inputData.getString(KEY_IDEMPOTENCY_KEY)?.trim()?.ifBlank { null }
            ?: "wf_$sessionId"
        if (sessionId.isEmpty()) {
            return Result.success()
        }

        val done = PhoneScenarioCoordinator.handleWorkoutFinishRequest(
            context = applicationContext,
            sessionId = sessionId,
            cycleId = cycleId,
            idempotencyKey = idempotencyKey,
            sourceNodeId = null,
        )
        return if (done) Result.success() else Result.retry()
    }

    companion object {
        private const val KEY_SESSION_ID = "session_id"
        private const val KEY_CYCLE_ID = "cycle_id"
        private const val KEY_IDEMPOTENCY_KEY = "idempotency_key"
        const val WORK_TAG = "aegis_workout_finish_v1"

        private fun uniqueWorkName(sessionId: String): String = "aegis_workout_finish_$sessionId"

        fun enqueue(
            context: Context,
            sessionId: String,
            cycleId: String?,
            idempotencyKey: String,
        ) {
            val cleanSid = sessionId.trim()
            if (cleanSid.isEmpty()) return
            val data = Data.Builder()
                .putString(KEY_SESSION_ID, cleanSid)
                .putString(KEY_CYCLE_ID, cycleId?.trim().orEmpty())
                .putString(KEY_IDEMPOTENCY_KEY, idempotencyKey.trim().ifBlank { "wf_$cleanSid" })
                .build()
            val req = OneTimeWorkRequestBuilder<PhoneWorkoutFinishWorker>()
                .addTag(WORK_TAG)
                .setConstraints(
                    Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()
                )
                .setInputData(data)
                .build()
            WorkManager.getInstance(context.applicationContext)
                .enqueueUniqueWork(
                    uniqueWorkName(cleanSid),
                    ExistingWorkPolicy.KEEP,
                    req,
                )
        }

        fun cancelForSession(context: Context, sessionId: String) {
            val cleanSid = sessionId.trim()
            if (cleanSid.isEmpty()) return
            runCatching {
                WorkManager.getInstance(context.applicationContext)
                    .cancelUniqueWork(uniqueWorkName(cleanSid))
            }
        }
    }
}
