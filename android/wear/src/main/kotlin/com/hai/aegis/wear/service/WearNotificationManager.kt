package com.hai.aegis.wear.service

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.util.Log
import androidx.concurrent.futures.await
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import androidx.wear.remote.interactions.RemoteActivityHelper
import com.hai.aegis.wear.MainActivity
import com.hai.aegis.wear.R
import com.hai.aegis.wear.transport.WearWorkoutConfirmationRequest
import java.net.URLEncoder

/**
 * S4-C native Wear OS notification manager:
 * 1. Interactive "Are you exercising?" notification with YES / NO action buttons.
 * 2. Native SpO2 stillness guidance notification while on-demand SpO2 runs.
 * 3. Supported Wear OS `RemoteActivityHelper` ("Open on phone") deep link helper for NO responses.
 *
 * Uses standard functional Wear OS UI (final design will be authored separately).
 */
object WearNotificationManager {
    private const val TAG = "AegisWearNotif"

    private const val CHANNEL_WORKOUT_CONFIRM = "aegis_wear_workout_confirm_v2"
    private const val CHANNEL_SPO2_GUIDANCE = "aegis_wear_spo2_guidance_v1"
    private const val CHANNEL_WORKOUT_ONGOING = "aegis_wear_workout_ongoing_v1"

    private const val NOTIF_ID_WORKOUT_CONFIRM = 4201
    private const val NOTIF_ID_SPO2_GUIDANCE = 4202
    private const val NOTIF_ID_WORKOUT_ONGOING = 4203

    // WEAR-NOTIF-02: Native system notification accent colors (Amber for workout confirmation prompt, Cyan for all other AEGIS notifications)
    const val COLOR_AMBER: Int = 0xFFF5A623.toInt()
    const val COLOR_CYAN: Int = 0xFF2CE8F5.toInt()

    const val ACTION_WORKOUT_REPLY_YES = "com.hai.aegis.wear.ACTION_WORKOUT_REPLY_YES"
    const val ACTION_WORKOUT_REPLY_NO = "com.hai.aegis.wear.ACTION_WORKOUT_REPLY_NO"
    const val ACTION_OPEN_WORKOUT_ALERT = "com.hai.aegis.wear.ACTION_OPEN_WORKOUT_ALERT"
    const val ACTION_OPEN_WORKOUT_MONITORING = "com.hai.aegis.wear.ACTION_OPEN_WORKOUT_MONITORING"

    const val EXTRA_REQUEST_ID = "request_id"
    const val EXTRA_EPISODE_ID = "episode_id"
    const val EXTRA_SESSION_ID = "session_id"
    const val EXTRA_TRIGGER_PULSE = "trigger_pulse"
    const val EXTRA_BASELINE_PULSE = "baseline_pulse"
    const val EXTRA_EXPIRES_AT_MS = "expires_at_utc_ms"
    const val EXTRA_EMERGENCY_CHAT_ID = "emergency_chat_id"

    @Volatile
    private var activeDisplayedWorkoutRequestId: String? = null

    private fun hasNotificationPermission(context: Context): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return true
        return ContextCompat.checkSelfPermission(
            context,
            android.Manifest.permission.POST_NOTIFICATIONS,
        ) == PackageManager.PERMISSION_GRANTED
    }

    private fun ensureChannels(context: Context): NotificationManager? {
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            ?: return null
        if (nm.getNotificationChannel(CHANNEL_WORKOUT_CONFIRM) == null) {
            nm.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_WORKOUT_CONFIRM,
                    "AEGIS Activity Confirmation",
                    NotificationManager.IMPORTANCE_HIGH,
                ).apply {
                    description = "Interactive confirmation when elevated heart rate is detected"
                    enableVibration(true)
                    vibrationPattern = longArrayOf(0L, 280L, 140L, 280L)
                    lockscreenVisibility = android.app.Notification.VISIBILITY_PUBLIC
                }
            )
        }
        if (nm.getNotificationChannel(CHANNEL_SPO2_GUIDANCE) == null) {
            nm.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_SPO2_GUIDANCE,
                    "AEGIS SpO2 Guidance",
                    NotificationManager.IMPORTANCE_DEFAULT,
                ).apply {
                    description = "Guidance to keep wrist still during SpO2 measurement"
                }
            )
        }
        if (nm.getNotificationChannel(CHANNEL_WORKOUT_ONGOING) == null) {
            nm.createNotificationChannel(
                NotificationChannel(
                    CHANNEL_WORKOUT_ONGOING,
                    "AEGIS Workout in Progress",
                    NotificationManager.IMPORTANCE_LOW,
                ).apply {
                    description = "Ongoing workout monitoring status and quick return to AEGIS"
                    enableVibration(false)
                    setSound(null, null)
                    setShowBadge(false)
                    lockscreenVisibility = android.app.Notification.VISIBILITY_PUBLIC
                }
            )
        }
        return nm
    }

    fun showWorkoutConfirmation(context: Context, req: WearWorkoutConfirmationRequest): Boolean {
        if (!hasNotificationPermission(context)) {
            Log.w(TAG, "POST_NOTIFICATIONS missing on Watch; cannot display workout confirmation ${req.requestId}")
            return false
        }
        val nm = ensureChannels(context) ?: return false

        val yesIntent = Intent(context, WearWorkoutReplyReceiver::class.java).apply {
            action = ACTION_WORKOUT_REPLY_YES
            putExtra(EXTRA_REQUEST_ID, req.requestId)
            putExtra(EXTRA_EPISODE_ID, req.episodeId)
            putExtra(EXTRA_EXPIRES_AT_MS, req.expiresAtUtcMs)
            putExtra(EXTRA_EMERGENCY_CHAT_ID, req.emergencyChatId)
        }
        val noIntent = Intent(context, WearWorkoutReplyReceiver::class.java).apply {
            action = ACTION_WORKOUT_REPLY_NO
            putExtra(EXTRA_REQUEST_ID, req.requestId)
            putExtra(EXTRA_EPISODE_ID, req.episodeId)
            putExtra(EXTRA_EXPIRES_AT_MS, req.expiresAtUtcMs)
            putExtra(EXTRA_EMERGENCY_CHAT_ID, req.emergencyChatId)
        }

        val openAlertIntent = Intent(context, MainActivity::class.java).apply {
            action = ACTION_OPEN_WORKOUT_ALERT
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra(EXTRA_REQUEST_ID, req.requestId)
            putExtra(EXTRA_EPISODE_ID, req.episodeId)
            putExtra(EXTRA_TRIGGER_PULSE, req.triggerPulse)
            putExtra(EXTRA_BASELINE_PULSE, req.baselinePulse)
            putExtra(EXTRA_EXPIRES_AT_MS, req.expiresAtUtcMs)
            putExtra(EXTRA_EMERGENCY_CHAT_ID, req.emergencyChatId)
        }

        val reqCodeBase = req.requestId.hashCode() and 0x7FFF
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
        val contentPi = PendingIntent.getActivity(
            context,
            reqCodeBase * 3 + 3,
            openAlertIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val notification = NotificationCompat.Builder(context, CHANNEL_WORKOUT_CONFIRM)
            .setSmallIcon(R.drawable.ic_aegis_notification)
            .setColor(COLOR_AMBER)
            .setContentTitle("Heart Rate Spike: ${req.triggerPulse} BPM")
            .setContentText("Are you exercising right now?")
            .setStyle(
                NotificationCompat.BigTextStyle().bigText(
                    "Are you exercising right now?"
                )
            )
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_EVENT)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setDefaults(NotificationCompat.DEFAULT_ALL)
            .setVibrate(longArrayOf(0L, 280L, 140L, 280L))
            .setLocalOnly(true)
            .setContentIntent(contentPi)
            .setAutoCancel(false)
            .setOnlyAlertOnce(false)
            .extend(NotificationCompat.WearableExtender())
            .addAction(
                NotificationCompat.Action.Builder(0, "YES", yesPi).build()
            )
            .addAction(
                NotificationCompat.Action.Builder(0, "NO", noPi).build()
            )
            .build()

        nm.notify(NOTIF_ID_WORKOUT_CONFIRM, notification)
        activeDisplayedWorkoutRequestId = req.requestId
        Log.i(TAG, "Displayed Wear OS workout confirmation notification (${req.requestId}, pulse=${req.triggerPulse})")
        return true
    }

    fun updateWorkoutConfirmationStatus(
        context: Context,
        title: String,
        text: String,
        ongoing: Boolean = false,
        onlyIfRequestId: String? = null,
    ) {
        val expected = onlyIfRequestId?.trim().orEmpty()
        val current = activeDisplayedWorkoutRequestId
        if (expected.isNotEmpty() && !current.isNullOrBlank() && current != expected) {
            Log.i(TAG, "Skipping status update for stale request $expected (active=$current)")
            return
        }
        if (!hasNotificationPermission(context)) return
        val nm = ensureChannels(context) ?: return
        val notification = NotificationCompat.Builder(context, CHANNEL_WORKOUT_CONFIRM)
            .setSmallIcon(R.drawable.ic_aegis_notification)
            .setColor(COLOR_CYAN)
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text))
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .setOngoing(ongoing)
            .setAutoCancel(!ongoing)
            .setOnlyAlertOnce(true)
            .build()
        nm.notify(NOTIF_ID_WORKOUT_CONFIRM, notification)
    }

    fun dismissWorkoutConfirmation(context: Context, onlyIfRequestId: String? = null) {
        val expected = onlyIfRequestId?.trim().orEmpty()
        val current = activeDisplayedWorkoutRequestId
        if (expected.isNotEmpty() && !current.isNullOrBlank() && current != expected) {
            Log.i(TAG, "Skipping dismiss for stale request $expected (active=$current)")
            return
        }
        activeDisplayedWorkoutRequestId = null
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            ?: return
        nm.cancel(NOTIF_ID_WORKOUT_CONFIRM)
    }

    fun showSpO2StillnessGuidance(context: Context, message: String = "Keep your wrist still (~30s)") {
        if (!hasNotificationPermission(context)) return
        val nm = ensureChannels(context) ?: return
        val notification = NotificationCompat.Builder(context, CHANNEL_SPO2_GUIDANCE)
            .setSmallIcon(R.drawable.ic_aegis_notification)
            .setColor(COLOR_CYAN)
            .setContentTitle("AEGIS Measuring SpO2")
            .setContentText(message)
            .setStyle(NotificationCompat.BigTextStyle().bigText(message))
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .build()
        nm.notify(NOTIF_ID_SPO2_GUIDANCE, notification)
    }

    fun dismissSpO2StillnessGuidance(context: Context) {
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            ?: return
        nm.cancel(NOTIF_ID_SPO2_GUIDANCE)
    }

    /**
     * WEAR-UI-01 TASK D: Persistent ongoing workout notification backed by the existing notification
     * infrastructure (no second FGS, no Full Screen Intent, no WakeLock, no screen wake).
     * Formats `HH:MM:SS` duration anchored strictly at `startedAtUtcMs` of the server WorkoutSession
     * with `setShowWhen(false)` and `setUsesChronometer(false)`, refreshed passively on existing HR
     * callbacks and `MainActivity.onPause()` (zero background timers or WakeLocks).
     */
    fun showOrUpdateActiveWorkoutNotification(
        context: Context,
        sessionId: String,
        startedAtUtcMs: Long,
        nowUtcMs: Long = System.currentTimeMillis(),
    ): Boolean {
        if (!hasNotificationPermission(context)) {
            Log.w(TAG, "POST_NOTIFICATIONS missing on Watch; cannot display ongoing workout notification")
            return false
        }
        val nm = ensureChannels(context) ?: return false
        val safeStartedAt = startedAtUtcMs.takeIf { it > 0L } ?: nowUtcMs
        val elapsedFormatted = com.hai.aegis.wear.ui.WorkoutSessionStatsCalculator.formatElapsedHhMmSs(
            startedAtUtcMs = safeStartedAt,
            nowUtcMs = nowUtcMs,
        )
        val openWorkoutIntent = Intent(context, MainActivity::class.java).apply {
            action = ACTION_OPEN_WORKOUT_MONITORING
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra(EXTRA_SESSION_ID, sessionId)
        }
        val openPi = PendingIntent.getActivity(
            context,
            NOTIF_ID_WORKOUT_ONGOING,
            openWorkoutIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val contentLine = "Workout in progress • $elapsedFormatted"
        val notification = NotificationCompat.Builder(context, CHANNEL_WORKOUT_ONGOING)
            .setSmallIcon(R.drawable.ic_aegis_notification)
            .setColor(COLOR_CYAN)
            .setContentTitle("AEGIS")
            .setContentText(contentLine)
            .setStyle(NotificationCompat.BigTextStyle().bigText("Workout in progress\n$elapsedFormatted"))
            .setShowWhen(false)
            .setUsesChronometer(false)
            .setOngoing(true)
            .setAutoCancel(false)
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setLocalOnly(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setCategory(NotificationCompat.CATEGORY_WORKOUT)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setContentIntent(openPi)
            .build()

        nm.notify(NOTIF_ID_WORKOUT_ONGOING, notification)
        return true
    }

    fun dismissActiveWorkoutNotification(context: Context) {
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            ?: return
        nm.cancel(NOTIF_ID_WORKOUT_ONGOING)
    }

    /**
     * Supported Wear OS `RemoteActivityHelper` mechanism ("Open on phone") for NO replies.
     * Respects Android phone lockscreen and system restrictions without bypassing them.
     */
    suspend fun openAthenaChatOnPhone(
        context: Context,
        emergencyChatId: String?,
        episodeId: String,
        requestId: String,
    ): Boolean {
        return try {
            val sb = StringBuilder("aegis://athena/chat?source=wear")
            sb.append("&episode_id=").append(URLEncoder.encode(episodeId, "UTF-8"))
            sb.append("&request_id=").append(URLEncoder.encode(requestId, "UTF-8"))
            if (!emergencyChatId.isNullOrBlank()) {
                sb.append("&chat_id=").append(URLEncoder.encode(emergencyChatId, "UTF-8"))
            }
            val intent = Intent(Intent.ACTION_VIEW)
                .addCategory(Intent.CATEGORY_BROWSABLE)
                .setData(Uri.parse(sb.toString()))
            RemoteActivityHelper(context.applicationContext)
                .startRemoteActivity(intent)
                .await()
            Log.i(TAG, "RemoteActivityHelper requested Open on phone for ATHENA chat ($emergencyChatId)")
            true
        } catch (t: Throwable) {
            Log.w(TAG, "RemoteActivityHelper Open on phone unavailable or failed: ${t.message}")
            false
        }
    }
}
