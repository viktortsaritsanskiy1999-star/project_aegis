package com.hai.aegis.wear

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch

/**
 * Receives YES / NO action taps from the Android system notification
 * ("Are you exercising?") without forcing the AEGIS app open on YES.
 */
class PhoneWorkoutNotificationReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        val isWorkout = when (action) {
            PhoneNotificationManager.ACTION_PHONE_WORKOUT_YES -> true
            PhoneNotificationManager.ACTION_PHONE_WORKOUT_NO -> false
            else -> return
        }
        val requestId = intent.getStringExtra(PhoneNotificationManager.EXTRA_REQUEST_ID)?.trim().orEmpty()
        val episodeId = intent.getStringExtra(PhoneNotificationManager.EXTRA_EPISODE_ID)?.trim().orEmpty()
        val expiresAtMs = intent.getLongExtra(PhoneNotificationManager.EXTRA_EXPIRES_AT_MS, 0L)
        val emergencyChatId = intent.getStringExtra(PhoneNotificationManager.EXTRA_EMERGENCY_CHAT_ID)?.trim()

        if (requestId.isEmpty() || episodeId.isEmpty()) {
            Log.w(TAG, "Ignoring malformed Android workout notification action ($action)")
            return
        }

        val pendingResult = goAsync()
        CoroutineScope(Dispatchers.IO).launch {
            try {
                PhoneScenarioCoordinator.handleWorkoutConfirmationReply(
                    context = context.applicationContext,
                    requestId = requestId,
                    episodeId = episodeId,
                    isWorkout = isWorkout,
                    surface = "phone_notification",
                    explicitExpiresAtMs = expiresAtMs,
                    explicitEmergencyChatId = emergencyChatId,
                )
            } catch (t: Throwable) {
                Log.e(TAG, "Failed handling Android workout notification reply ($requestId): ${t.message}", t)
            } finally {
                pendingResult.finish()
            }
        }
    }

    companion object {
        private const val TAG = "AegisPhoneWorkoutRx"
    }
}
