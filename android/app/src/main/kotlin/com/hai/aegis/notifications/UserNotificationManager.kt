package com.hai.aegis.notifications

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.util.Log
import androidx.core.app.NotificationCompat
import com.hai.aegis.MainActivity
import com.hai.aegis.R
import com.hai.aegis.wear.PhoneNotificationManager
import com.hai.aegis.wear.WearRelayStorage
import java.net.URLEncoder
import java.security.MessageDigest

/**
 * NOTIF-01 — Native Android User Notification Manager (Phone + Standard Wear OS Mirroring).
 *
 * Strictly manages the three approved user notification types:
 * 1. `athena_message`        — Title: "Athena"                | Text: "You have a new message from Athena."
 * 2. `wellness_daily`        — Title: "Wellness Daily"        | Text: "Your daily wellness report is ready."
 * 3. `weekly_medical_update` — Title: "Weekly Medical Update" | Text: "Your medical system reports have been updated for the past week."
 *
 * Architectural Guarantees:
 * - Completely separate channels, tags, and ID range (`100_000..999_999_999`) from existing
 *   Workout / Mode 2 / SOS / Emergency notifications (`5201`, `5202`).
 * - NEVER sets `setLocalOnly(true)` so Android / Wear OS natively mirrors all three types to
 *   Galaxy Watch8 Classic with standard "Open on phone" and automatic dismissal sync.
 * - Each independent event gets a unique `(tag, notifIntId)` so unread notifications accumulate
 *   without overwriting one another, while redelivery of the same event NEVER creates duplicates.
 * - Opening or cancelling one notification NEVER deletes other independent notifications.
 * - Swipe-dismissing a notification NEVER marks the message or report as read.
 */
object UserNotificationManager {
    private const val TAG = "AegisUserNotif"

    const val TYPE_ATHENA_MESSAGE = "athena_message"
    const val TYPE_WELLNESS_DAILY = "wellness_daily"
    const val TYPE_WEEKLY_MEDICAL_UPDATE = "weekly_medical_update"

    const val CHANNEL_ATHENA_MESSAGES = "aegis_user_athena_messages_v1"
    const val CHANNEL_WELLNESS_DAILY = "aegis_user_wellness_daily_v1"
    const val CHANNEL_WEEKLY_UPDATE = "aegis_user_weekly_update_v1"

    private const val NOTIF_ID_MIN = 100_000
    private const val NOTIF_ID_RANGE = 800_000_000

    // WEAR-NOTIF-02: Native Cyan accent for Athena, Wellness Daily, and Weekly Medical Update notifications
    const val COLOR_CYAN: Int = 0xFF2CE8F5.toInt()

    data class IncomingUserNotification(
        val notificationId: String,
        val notificationType: String,
        val patientHash: String,
        val cycleId: String,
        val entityId: String,
        val chatId: String = "",
        val messageId: String = "",
        val reportId: String = "",
        val calendarWeek: Int? = null,
        val calendarDay: Int? = null,
        val sprintId: String = "",
        val sprintNumber: Int? = null,
    )

    enum class HandleOutcome {
        DISPLAYED,
        SUPPRESSED_VISIBLE_CHAT,
        SKIPPED_ALREADY_DELIVERED,
        SKIPPED_ALREADY_READ,
        REJECTED_PATIENT_OR_CYCLE_MISMATCH,
        REJECTED_INVALID_PAYLOAD,
        SKIPPED_NO_PERMISSION,
    }

    fun stableNotifIntId(notificationId: String): Int {
        val digest = MessageDigest.getInstance("SHA-256")
            .digest(notificationId.trim().toByteArray(Charsets.UTF_8))
        val raw = ((digest[0].toInt() and 0x7F) shl 24) or
            ((digest[1].toInt() and 0xFF) shl 16) or
            ((digest[2].toInt() and 0xFF) shl 8) or
            (digest[3].toInt() and 0xFF)
        return NOTIF_ID_MIN + (raw % NOTIF_ID_RANGE)
    }

    fun notificationTag(notificationId: String): String =
        "aegis_unotif:${notificationId.trim()}"

    fun ensureChannels(context: Context): NotificationManager? {
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            ?: return null
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            if (nm.getNotificationChannel(CHANNEL_ATHENA_MESSAGES) == null) {
                nm.createNotificationChannel(
                    NotificationChannel(
                        CHANNEL_ATHENA_MESSAGES,
                        "Athena",
                        NotificationManager.IMPORTANCE_HIGH,
                    ).apply {
                        description = "Proactive messages from Athena"
                        enableVibration(true)
                        setShowBadge(true)
                    }
                )
            }
            if (nm.getNotificationChannel(CHANNEL_WELLNESS_DAILY) == null) {
                nm.createNotificationChannel(
                    NotificationChannel(
                        CHANNEL_WELLNESS_DAILY,
                        "Wellness Daily",
                        NotificationManager.IMPORTANCE_HIGH,
                    ).apply {
                        description = "Daily wellness report readiness notifications"
                        enableVibration(true)
                        setShowBadge(true)
                    }
                )
            }
            if (nm.getNotificationChannel(CHANNEL_WEEKLY_UPDATE) == null) {
                nm.createNotificationChannel(
                    NotificationChannel(
                        CHANNEL_WEEKLY_UPDATE,
                        "Weekly Medical Update",
                        NotificationManager.IMPORTANCE_HIGH,
                    ).apply {
                        description = "Weekly medical system report updates"
                        enableVibration(true)
                        setShowBadge(true)
                    }
                )
            }
        }
        return nm
    }

    fun buildDeepLinkUri(event: IncomingUserNotification): Uri {
        fun enc(v: String): String = URLEncoder.encode(v, "UTF-8")
        return when (event.notificationType) {
            TYPE_ATHENA_MESSAGE -> {
                val sb = StringBuilder("aegis://athena/chat?source=user_notif")
                sb.append("&notification_id=").append(enc(event.notificationId))
                sb.append("&cycle_id=").append(enc(event.cycleId))
                if (event.chatId.isNotBlank()) {
                    sb.append("&chat_id=").append(enc(event.chatId))
                }
                if (event.messageId.isNotBlank()) {
                    sb.append("&message_id=").append(enc(event.messageId))
                }
                Uri.parse(sb.toString())
            }
            TYPE_WELLNESS_DAILY -> {
                val sb = StringBuilder("aegis://wellness/daily?source=user_notif")
                sb.append("&notification_id=").append(enc(event.notificationId))
                sb.append("&cycle_id=").append(enc(event.cycleId))
                if (event.reportId.isNotBlank()) {
                    sb.append("&report_id=").append(enc(event.reportId))
                }
                if (event.calendarWeek != null) {
                    sb.append("&week=").append(event.calendarWeek)
                }
                if (event.calendarDay != null) {
                    sb.append("&day=").append(event.calendarDay)
                }
                Uri.parse(sb.toString())
            }
            else -> {
                val sb = StringBuilder("aegis://dashboard?source=user_notif")
                sb.append("&notification_id=").append(enc(event.notificationId))
                sb.append("&cycle_id=").append(enc(event.cycleId))
                if (event.sprintId.isNotBlank()) {
                    sb.append("&sprint_id=").append(enc(event.sprintId))
                }
                if (event.sprintNumber != null) {
                    sb.append("&sprint_number=").append(event.sprintNumber)
                }
                Uri.parse(sb.toString())
            }
        }
    }

    /**
     * Evaluates an incoming zero-PHI notification event (from FCM or offline pending sync)
     * against patient isolation, cycle scope, deduplication, read state, and open-chat visibility.
     */
    fun handleIncomingNotificationEvent(
        context: Context,
        event: IncomingUserNotification,
    ): HandleOutcome {
        val appContext = context.applicationContext
        val nid = event.notificationId.trim()
        val type = event.notificationType.trim()
        val pHash = event.patientHash.trim()
        val cycleId = event.cycleId.trim()
        val entityId = event.entityId.trim()

        if (nid.isEmpty() || pHash.isEmpty() || cycleId.isEmpty() || entityId.isEmpty()) {
            return HandleOutcome.REJECTED_INVALID_PAYLOAD
        }
        if (type != TYPE_ATHENA_MESSAGE &&
            type != TYPE_WELLNESS_DAILY &&
            type != TYPE_WEEKLY_MEDICAL_UPDATE
        ) {
            return HandleOutcome.REJECTED_INVALID_PAYLOAD
        }

        // Strict patient isolation against Keystore-encrypted bound session
        val session = WearRelayStorage.readSessionBinding(appContext)
        if (session == null || session.patientId.isBlank()) {
            Log.i(TAG, "Dropping notification $nid: no authenticated bound session")
            return HandleOutcome.REJECTED_PATIENT_OR_CYCLE_MISMATCH
        }
        val boundHash = UserNotificationStorage.patientHash(session.patientId)
        if (boundHash != pHash) {
            Log.w(TAG, "Dropping notification $nid: patient hash mismatch")
            return HandleOutcome.REJECTED_PATIENT_OR_CYCLE_MISMATCH
        }
        if (session.cycleId.isNotBlank() && session.cycleId != cycleId) {
            Log.i(TAG, "Dropping notification $nid: cycle mismatch (event=$cycleId bound=${session.cycleId})")
            return HandleOutcome.REJECTED_PATIENT_OR_CYCLE_MISMATCH
        }

        // Deduplication: redelivering the same event NEVER creates a duplicate
        if (UserNotificationStorage.isNotificationDelivered(appContext, boundHash, nid)) {
            UserNotificationStorage.enqueuePendingAckIds(appContext, boundHash, listOf(nid))
            Log.i(TAG, "Skipping duplicate notification $nid ($type)")
            return HandleOutcome.SKIPPED_ALREADY_DELIVERED
        }

        // Read-state check: NEVER show notifications for already-read messages or reports
        if (type == TYPE_ATHENA_MESSAGE) {
            val msgId = event.messageId.ifBlank { entityId }
            if (UserNotificationStorage.isCuratorMessageSeen(appContext, boundHash, cycleId, msgId)) {
                UserNotificationStorage.markNotificationDelivered(appContext, boundHash, nid)
                UserNotificationStorage.enqueuePendingAckIds(appContext, boundHash, listOf(nid))
                Log.i(TAG, "Skipping already-seen Athena message notification $nid (msg=$msgId)")
                return HandleOutcome.SKIPPED_ALREADY_READ
            }
            if (event.chatId.isNotBlank() &&
                UserNotificationStorage.isChatCurrentlyVisible(boundHash, cycleId, event.chatId)
            ) {
                UserNotificationStorage.markNotificationDelivered(appContext, boundHash, nid)
                UserNotificationStorage.enqueuePendingAckIds(appContext, boundHash, listOf(nid))
                Log.i(TAG, "Suppressing Athena notification $nid: target chat ${event.chatId} is actively open")
                return HandleOutcome.SUPPRESSED_VISIBLE_CHAT
            }
        } else if (type == TYPE_WELLNESS_DAILY) {
            val repId = event.reportId.ifBlank { entityId }
            if (UserNotificationStorage.isWellnessReportRead(appContext, boundHash, cycleId, repId)) {
                UserNotificationStorage.markNotificationDelivered(appContext, boundHash, nid)
                UserNotificationStorage.enqueuePendingAckIds(appContext, boundHash, listOf(nid))
                Log.i(TAG, "Skipping already-read Wellness Daily notification $nid (report=$repId)")
                return HandleOutcome.SKIPPED_ALREADY_READ
            }
        }

        if (!PhoneNotificationManager.hasNotificationPermission(appContext)) {
            Log.w(TAG, "POST_NOTIFICATIONS not granted; cannot display notification $nid")
            return HandleOutcome.SKIPPED_NO_PERMISSION
        }

        val nm = ensureChannels(appContext) ?: return HandleOutcome.SKIPPED_NO_PERMISSION

        val channelId: String
        val title: String
        val text: String
        val category: String
        when (type) {
            TYPE_ATHENA_MESSAGE -> {
                channelId = CHANNEL_ATHENA_MESSAGES
                title = "Athena"
                text = "You have a new message from Athena."
                category = NotificationCompat.CATEGORY_MESSAGE
            }
            TYPE_WELLNESS_DAILY -> {
                channelId = CHANNEL_WELLNESS_DAILY
                title = "Wellness Daily"
                text = "Your daily wellness report is ready."
                category = NotificationCompat.CATEGORY_RECOMMENDATION
            }
            else -> {
                channelId = CHANNEL_WEEKLY_UPDATE
                title = "Weekly Medical Update"
                text = "Your medical system reports have been updated for the past week."
                category = NotificationCompat.CATEGORY_STATUS
            }
        }

        val notifIntId = stableNotifIntId(nid)
        val tag = notificationTag(nid)
        val deepLinkUri = buildDeepLinkUri(event)

        val openIntent = Intent(Intent.ACTION_VIEW, deepLinkUri, appContext, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or
                Intent.FLAG_ACTIVITY_SINGLE_TOP or
                Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val contentPi = PendingIntent.getActivity(
            appContext,
            notifIntId,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        // Intentionally NO `.setLocalOnly(true)` so Wear OS natively mirrors to Galaxy Watch8 Classic
        // with standard "Open on phone" action and automatic dismissal sync.
        val notification = NotificationCompat.Builder(appContext, channelId)
            .setSmallIcon(R.drawable.ic_aegis_notification)
            .setColor(COLOR_CYAN)
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(category)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setContentIntent(contentPi)
            .setAutoCancel(true)
            .setOnlyAlertOnce(true)
            .build()

        nm.notify(tag, notifIntId, notification)

        UserNotificationStorage.markNotificationDelivered(appContext, boundHash, nid)
        UserNotificationStorage.saveActiveNotification(
            appContext,
            UserNotificationStorage.ActiveNotifRecord(
                notificationId = nid,
                notificationType = type,
                patientHash = boundHash,
                cycleId = cycleId,
                entityId = entityId,
                chatId = event.chatId,
                messageId = event.messageId.ifBlank { if (type == TYPE_ATHENA_MESSAGE) entityId else "" },
                reportId = event.reportId.ifBlank { if (type == TYPE_WELLNESS_DAILY) entityId else "" },
                calendarWeek = event.calendarWeek,
                calendarDay = event.calendarDay,
                tag = tag,
                notifIntId = notifIntId,
            ),
        )
        UserNotificationStorage.enqueuePendingAckIds(appContext, boundHash, listOf(nid))
        Log.i(TAG, "Displayed NOTIF-01 notification id=$nid type=$type intId=$notifIntId")
        return HandleOutcome.DISPLAYED
    }

    /**
     * Cancels ONLY the active Athena notifications corresponding to the given [messageIds]
     * for `(patientId, cycleId)`. Because Wear OS mirrors phone notifications natively,
     * cancelling on the phone immediately removes them from Galaxy Watch8 Classic as well,
     * while leaving all other unread Athena messages, Wellness Daily, and Weekly Medical Update
     * notifications untouched.
     */
    fun cancelNotificationsForCuratorMessages(
        context: Context,
        patientId: String,
        cycleId: String,
        messageIds: Collection<String>,
    ): Int {
        val cleanPatient = patientId.trim()
        val cleanCycle = cycleId.trim()
        val targetSet = messageIds.map { it.trim() }.filter { it.isNotEmpty() }.toSet()
        if (cleanPatient.isEmpty() || cleanCycle.isEmpty() || targetSet.isEmpty()) return 0

        val appContext = context.applicationContext
        val pHash = UserNotificationStorage.patientHash(cleanPatient)
        UserNotificationStorage.recordSeenCuratorMessages(appContext, pHash, cleanCycle, targetSet)

        val nm = appContext.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
        val active = UserNotificationStorage.listActiveNotifications(appContext)
        val matchedIds = mutableListOf<String>()
        for (rec in active) {
            if (rec.notificationType == TYPE_ATHENA_MESSAGE &&
                rec.patientHash == pHash &&
                rec.cycleId == cleanCycle &&
                (targetSet.contains(rec.messageId) || targetSet.contains(rec.entityId))
            ) {
                nm?.cancel(rec.tag, rec.notifIntId)
                matchedIds.add(rec.notificationId)
            }
        }
        if (matchedIds.isNotEmpty()) {
            UserNotificationStorage.removeActiveNotifications(appContext, matchedIds)
            Log.i(TAG, "Cancelled ${matchedIds.size} read Athena notification(s) on phone & mirrored watch")
        }
        return matchedIds.size
    }

    /**
     * Cancels ONLY the active Wellness Daily notification matching the read report.
     */
    fun cancelNotificationForWellnessReport(
        context: Context,
        patientId: String,
        cycleId: String,
        reportId: String,
        calendarWeek: Int? = null,
        calendarDay: Int? = null,
    ): Int {
        val cleanPatient = patientId.trim()
        val cleanCycle = cycleId.trim()
        val cleanReport = reportId.trim()
        if (cleanPatient.isEmpty() || cleanCycle.isEmpty() || cleanReport.isEmpty()) return 0

        val appContext = context.applicationContext
        val pHash = UserNotificationStorage.patientHash(cleanPatient)
        UserNotificationStorage.recordReadWellnessReports(appContext, pHash, cleanCycle, listOf(cleanReport))

        val nm = appContext.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
        val active = UserNotificationStorage.listActiveNotifications(appContext)
        val matchedIds = mutableListOf<String>()
        for (rec in active) {
            if (rec.notificationType == TYPE_WELLNESS_DAILY &&
                rec.patientHash == pHash &&
                rec.cycleId == cleanCycle &&
                (rec.reportId == cleanReport ||
                    rec.entityId == cleanReport ||
                    (calendarWeek != null && calendarDay != null &&
                        rec.calendarWeek == calendarWeek && rec.calendarDay == calendarDay))
            ) {
                nm?.cancel(rec.tag, rec.notifIntId)
                matchedIds.add(rec.notificationId)
            }
        }
        if (matchedIds.isNotEmpty()) {
            UserNotificationStorage.removeActiveNotifications(appContext, matchedIds)
            Log.i(TAG, "Cancelled ${matchedIds.size} read Wellness Daily notification(s)")
        }
        return matchedIds.size
    }

    fun cancelNotificationById(context: Context, notificationId: String) {
        val nid = notificationId.trim()
        if (nid.isEmpty()) return
        val appContext = context.applicationContext
        val nm = appContext.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
        nm?.cancel(notificationTag(nid), stableNotifIntId(nid))
        UserNotificationStorage.removeActiveNotifications(appContext, listOf(nid))
    }

    /**
     * Dismisses ONLY NOTIF-01 user notifications (for patient switch / logout / cycle switch).
     * NEVER touches existing Workout / Mode 2 / Emergency scenario notifications (`5201`, `5202`).
     */
    fun dismissAllUserNotifications(context: Context) {
        val appContext = context.applicationContext
        val nm = appContext.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
        val removed = UserNotificationStorage.clearAllActiveNotifications(appContext)
        for (rec in removed) {
            nm?.cancel(rec.tag, rec.notifIntId)
        }
        UserNotificationStorage.clearSessionScopedTransientState(appContext)
        if (removed.isNotEmpty()) {
            Log.i(TAG, "Dismissed ${removed.size} NOTIF-01 user notification(s) on session boundary")
        }
    }
}
