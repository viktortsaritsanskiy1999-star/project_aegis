package com.hai.aegis.wear.service

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

/**
 * Receives YES / NO action taps from the Wear OS "Are you exercising?" notification
 * and forwards them to [WearSensorRuntime] with idempotency and expiry enforcement.
 */
class WearWorkoutReplyReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        val isWorkout = when (action) {
            WearNotificationManager.ACTION_WORKOUT_REPLY_YES -> true
            WearNotificationManager.ACTION_WORKOUT_REPLY_NO -> false
            else -> return
        }
        val requestId = intent.getStringExtra(WearNotificationManager.EXTRA_REQUEST_ID)?.trim().orEmpty()
        val episodeId = intent.getStringExtra(WearNotificationManager.EXTRA_EPISODE_ID)?.trim().orEmpty()
        val expiresAtMs = intent.getLongExtra(WearNotificationManager.EXTRA_EXPIRES_AT_MS, 0L)
        val emergencyChatId = intent.getStringExtra(WearNotificationManager.EXTRA_EMERGENCY_CHAT_ID)?.trim()

        if (requestId.isEmpty() || episodeId.isEmpty()) {
            Log.w(TAG, "Ignoring malformed Wear workout notification action ($action)")
            return
        }

        val pendingResult = goAsync()
        WearSensorRuntime.getInstance(context).handleWearWorkoutConfirmationTap(
            requestId = requestId,
            episodeId = episodeId,
            isWorkout = isWorkout,
            expiresAtUtcMs = expiresAtMs,
            emergencyChatId = emergencyChatId,
            onFinished = { pendingResult.finish() },
        )
    }

    companion object {
        private const val TAG = "AegisWearWorkoutReply"
    }
}
