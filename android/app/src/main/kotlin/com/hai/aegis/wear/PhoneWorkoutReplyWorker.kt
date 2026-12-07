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
 * WorkManager retry worker ensuring interactive YES / NO workout confirmation replies
 * from Android or Wear OS notifications survive transient offline windows using the
 * exact same canonical `Idempotency-Key` (`requestId`).
 */
class PhoneWorkoutReplyWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val requestId = inputData.getString(KEY_REQUEST_ID)?.trim().orEmpty()
        val episodeId = inputData.getString(KEY_EPISODE_ID)?.trim().orEmpty()
        val isWorkout = inputData.getBoolean(KEY_IS_WORKOUT, false)
        val surface = inputData.getString(KEY_SURFACE)?.trim().orEmpty().ifBlank { "phone_notification" }
        val expiresAtMs = inputData.getLong(KEY_EXPIRES_AT_MS, 0L)
        if (requestId.isEmpty() || episodeId.isEmpty()) {
            return Result.success()
        }

        val done = PhoneScenarioCoordinator.handleWorkoutConfirmationReply(
            context = applicationContext,
            requestId = requestId,
            episodeId = episodeId,
            isWorkout = isWorkout,
            surface = surface,
            explicitExpiresAtMs = expiresAtMs,
        )
        return if (done) Result.success() else Result.retry()
    }

    companion object {
        private const val KEY_REQUEST_ID = "request_id"
        private const val KEY_EPISODE_ID = "episode_id"
        private const val KEY_IS_WORKOUT = "is_workout"
        private const val KEY_SURFACE = "surface"
        private const val KEY_EXPIRES_AT_MS = "expires_at_utc_ms"
        const val WORK_TAG = "aegis_workout_reply_v1"

        fun enqueue(
            context: Context,
            requestId: String,
            episodeId: String,
            isWorkout: Boolean,
            surface: String,
            expiresAtUtcMs: Long = 0L,
        ) {
            val data = Data.Builder()
                .putString(KEY_REQUEST_ID, requestId)
                .putString(KEY_EPISODE_ID, episodeId)
                .putBoolean(KEY_IS_WORKOUT, isWorkout)
                .putString(KEY_SURFACE, surface)
                .putLong(KEY_EXPIRES_AT_MS, expiresAtUtcMs)
                .build()
            val req = OneTimeWorkRequestBuilder<PhoneWorkoutReplyWorker>()
                .addTag(WORK_TAG)
                .setConstraints(
                    Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()
                )
                .setInputData(data)
                .build()
            WorkManager.getInstance(context.applicationContext)
                .enqueueUniqueWork(
                    "aegis_workout_reply_$requestId",
                    ExistingWorkPolicy.KEEP,
                    req,
                )
        }
    }
}
