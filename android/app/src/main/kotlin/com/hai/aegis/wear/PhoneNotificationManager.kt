package com.hai.aegis.wear

import android.app.KeyguardManager
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.hai.aegis.MainActivity
import com.hai.aegis.R
import java.net.URLEncoder

/**
 * S4-C Android notification manager on the smartphone:
 * - Interactive "Are you exercising?" notification with YES / NO action buttons.
 * - Tap-to-open ATHENA chat notification when NO is answered while locked or from Watch.
 * - Strictly respects Android lockscreen & POST_NOTIFICATIONS runtime permissions.
 */
object PhoneNotificationManager {
    private const val TAG = "AegisPhoneNotif"

    private const val CHANNEL_WORKOUT_CONFIRM = "aegis_phone_workout_confirm_v1"
    private const val CHANNEL_ATHENA_CHAT = "aegis_phone_athena_chat_v1"

    private const val NOTIF_ID_WORKOUT_CONFIRM = 5201
    private const val NOTIF_ID_ATHENA_CHAT = 5202

    // WEAR-NOTIF-02: Native system notification accent colors
    const val COLOR_AMBER: Int = 0xFFF5A623.toInt()
    const val COLOR_CYAN: Int = 0xFF2CE8F5.toInt()

    const val ACTION_PHONE_WORKOUT_YES = "com.hai.aegis.phone.ACTION_WORKOUT_REPLY_YES"
    const val ACTION_PHONE_WORKOUT_NO = "com.hai.aegis.phone.ACTION_WORKOUT_REPLY_NO"

    const val EXTRA_REQUEST_ID = "request_id"
    const val EXTRA_EPISODE_ID = "episode_id"
    const val EXTRA_EMERGENCY_CHAT_ID = "emergency_chat_id"
    const val EXTRA_EXPIRES_AT_MS = "expires_at_utc_ms"

    @Volatile
    private var activeDisplayedWorkoutRequestId: String? = null

    fun hasNotificationPermission(context: Context): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return true
        return ContextCompat.checkSelfPermission(
            context,
            android.Manifest.permission.POST_NOTIFICATIONS,
        ) == PackageManager.PERMISSION_GRANTED
    }

    fun isDeviceUnlockedAndInteractive(context: Context): Boolean {
        val pm = context.getSystemService(Context.POWER_SERVICE) as? PowerManager
        val km = context.getSystemService(Context.KEYGUARD_SERVICE) as? KeyguardManager
        val interactive = pm?.isInteractive ?: false
        val locked = km?.isKeyguardLocked ?: true
        return interactive && !locked
    }

    private fun ensureChannels(context: Context): NotificationManager? {
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            ?: return null
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            if (nm.getNotificationChannel(CHANNEL_WORKOUT_CONFIRM) == null) {
                nm.createNotificationChannel(
                    NotificationChannel(
                        CHANNEL_WORKOUT_CONFIRM,
                        "AEGIS Activity Confirmation",
                        NotificationManager.IMPORTANCE_HIGH,
                    ).apply {
                        description = "Interactive YES / NO confirmation when elevated heart rate is detected"
                        enableVibration(true)
                    }
                )
            }
            if (nm.getNotificationChannel(CHANNEL_ATHENA_CHAT) == null) {
                nm.createNotificationChannel(
                    NotificationChannel(
                        CHANNEL_ATHENA_CHAT,
                        "AEGIS ATHENA Alerts",
                        NotificationManager.IMPORTANCE_HIGH,
                    ).apply {
                        description = "Direct link to ATHENA chat following an elevated pulse event"
                        enableVibration(true)
                    }
                )
            }
        }
        return nm
    }

    fun buildAthenaDeepLinkUri(
        emergencyChatId: String?,
        episodeId: String,
        requestId: String,
        emergencyTrigger: Boolean = false,
        source: String = "phone_notification",
    ): Uri {
        val sb = StringBuilder("aegis://athena/chat?source=").append(URLEncoder.encode(source, "UTF-8"))
        sb.append("&episode_id=").append(URLEncoder.encode(episodeId, "UTF-8"))
        sb.append("&request_id=").append(URLEncoder.encode(requestId, "UTF-8"))
        sb.append("&emergency_trigger=").append(if (emergencyTrigger) "1" else "0")
        if (!emergencyChatId.isNullOrBlank()) {
            sb.append("&chat_id=").append(URLEncoder.encode(emergencyChatId, "UTF-8"))
        }
        return Uri.parse(sb.toString())
    }

    fun showWorkoutConfirmation(
        context: Context,
        requestId: String,
        episodeId: String,
        triggerPulse: Int,
        baselinePulse: Int,
        expiresAtUtcMs: Long,
        emergencyChatId: String?,
    ): Boolean {
        if (!hasNotificationPermission(context)) {
            Log.w(TAG, "POST_NOTIFICATIONS not granted on phone; skipping Android workout notification ($requestId)")
            return false
        }
        val nm = ensureChannels(context) ?: return false

        val yesIntent = Intent(context, PhoneWorkoutNotificationReceiver::class.java).apply {
            action = ACTION_PHONE_WORKOUT_YES
            putExtra(EXTRA_REQUEST_ID, requestId)
            putExtra(EXTRA_EPISODE_ID, episodeId)
            putExtra(EXTRA_EXPIRES_AT_MS, expiresAtUtcMs)
            putExtra(EXTRA_EMERGENCY_CHAT_ID, emergencyChatId)
        }
        val noIntent = Intent(context, PhoneWorkoutNotificationReceiver::class.java).apply {
            action = ACTION_PHONE_WORKOUT_NO
            putExtra(EXTRA_REQUEST_ID, requestId)
            putExtra(EXTRA_EPISODE_ID, episodeId)
            putExtra(EXTRA_EXPIRES_AT_MS, expiresAtUtcMs)
            putExtra(EXTRA_EMERGENCY_CHAT_ID, emergencyChatId)
        }

        val reqCodeBase = requestId.hashCode() and 0x7FFF
        val yesPi = PendingIntent.getBroadcast(
            context,
            reqCodeBase * 3 + 1,
            yesIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val noPi = PendingIntent.getBroadcast(
            context,
            reqCodeBase * 3 + 2,
            noIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val openAppIntent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val contentPi = PendingIntent.getActivity(
            context,
            reqCodeBase * 3 + 3,
            openAppIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val notification = NotificationCompat.Builder(context, CHANNEL_WORKOUT_CONFIRM)
            .setSmallIcon(R.drawable.ic_aegis_notification)
            .setColor(COLOR_AMBER)
            .setContentTitle("Heart Rate Spike: $triggerPulse BPM")
            .setContentText("Are you exercising right now?")
            .setStyle(
                NotificationCompat.BigTextStyle().bigText(
                    "Are you exercising right now?"
                )
            )
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_EVENT)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setLocalOnly(true)
            .setContentIntent(contentPi)
            .setAutoCancel(false)
            .addAction(0, "YES", yesPi)
            .addAction(0, "NO", noPi)
            .build()

        nm.notify(NOTIF_ID_WORKOUT_CONFIRM, notification)
        activeDisplayedWorkoutRequestId = requestId
        Log.i(TAG, "Displayed Android workout confirmation notification ($requestId, pulse=$triggerPulse)")
        return true
    }

    fun showOpenAthenaChatNotification(
        context: Context,
        emergencyChatId: String?,
        episodeId: String,
        requestId: String,
        emergencyTrigger: Boolean,
        replyPreview: String?,
    ): Boolean {
        if (!hasNotificationPermission(context)) return false
        val nm = ensureChannels(context) ?: return false

        val deepLinkUri = buildAthenaDeepLinkUri(
            emergencyChatId = emergencyChatId,
            episodeId = episodeId,
            requestId = requestId,
            emergencyTrigger = emergencyTrigger,
            source = "athena_notification",
        )
        val openIntent = Intent(Intent.ACTION_VIEW, deepLinkUri, context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pi = PendingIntent.getActivity(
            context,
            (requestId.hashCode() and 0x7FFF) + 1000,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val bodyText = replyPreview?.takeIf { it.isNotBlank() }?.take(180)
            ?: "Tap to continue in ATHENA chat regarding your elevated heart rate."

        val notification = NotificationCompat.Builder(context, CHANNEL_ATHENA_CHAT)
            .setSmallIcon(R.drawable.ic_aegis_notification)
            .setColor(COLOR_CYAN)
            .setContentTitle("AEGIS — Open ATHENA Chat")
            .setContentText(bodyText)
            .setStyle(NotificationCompat.BigTextStyle().bigText(bodyText))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_MESSAGE)
            .setContentIntent(pi)
            .setAutoCancel(true)
            .build()

        nm.notify(NOTIF_ID_ATHENA_CHAT, notification)
        return true
    }

    fun dismissWorkoutConfirmation(context: Context, onlyIfRequestId: String? = null) {
        val expected = onlyIfRequestId?.trim().orEmpty()
        val current = activeDisplayedWorkoutRequestId
        if (expected.isNotEmpty() && !current.isNullOrBlank() && current != expected) {
            Log.i(TAG, "Skipping dismiss for stale Android workout notification $expected (active=$current)")
            return
        }
        activeDisplayedWorkoutRequestId = null
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            ?: return
        nm.cancel(NOTIF_ID_WORKOUT_CONFIRM)
    }

    fun dismissAllScenarioNotifications(context: Context) {
        activeDisplayedWorkoutRequestId = null
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            ?: return
        nm.cancel(NOTIF_ID_WORKOUT_CONFIRM)
        nm.cancel(NOTIF_ID_ATHENA_CHAT)
    }
}
