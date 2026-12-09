package com.hai.aegis.notifications

import android.util.Log
import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage

/**
 * NOTIF-01 — Native Android Firebase Cloud Messaging receiver.
 *
 * Wakes reliably even when AEGIS is minimized/killed and the phone screen is locked (Doze Mode),
 * with ZERO permanent polling, ZERO extra WakeLock, and ZERO extra Foreground Service.
 *
 * Receives strictly zero-PHI data-only payloads and delegates validation, patient isolation,
 * deduplication, open-chat suppression, and native Android/Wear notification posting to
 * [UserNotificationManager].
 */
class AegisFirebaseMessagingService : FirebaseMessagingService() {

    override fun onNewToken(token: String) {
        super.onNewToken(token)
        val clean = token.trim()
        if (clean.isEmpty()) return
        Log.i(TAG, "Received refreshed FCM registration token")
        UserNotificationStorage.saveLatestFcmToken(applicationContext, clean)
        UserNotificationStorage.clearRegisteredTokenSignature(applicationContext)
        UserNotificationSyncWorker.enqueueTokenRegister(applicationContext)
    }

    override fun onMessageReceived(remoteMessage: RemoteMessage) {
        super.onMessageReceived(remoteMessage)
        val data = remoteMessage.data
        if (data.isEmpty()) {
            Log.w(TAG, "Ignoring empty FCM message")
            return
        }

        val event = UserNotificationManager.IncomingUserNotification(
            notificationId = data["notification_id"].orEmpty().trim(),
            notificationType = data["notification_type"].orEmpty().trim(),
            patientHash = data["patient_hash"].orEmpty().trim(),
            cycleId = data["cycle_id"].orEmpty().trim(),
            entityId = data["entity_id"].orEmpty().trim(),
            chatId = data["chat_id"].orEmpty().trim(),
            messageId = data["message_id"].orEmpty().trim(),
            reportId = data["report_id"].orEmpty().trim(),
            calendarWeek = data["calendar_week"]?.trim()?.toIntOrNull(),
            calendarDay = data["calendar_day"]?.trim()?.toIntOrNull(),
            sprintId = data["sprint_id"].orEmpty().trim(),
            sprintNumber = data["sprint_number"]?.trim()?.toIntOrNull(),
        )

        val outcome = UserNotificationManager.handleIncomingNotificationEvent(
            context = applicationContext,
            event = event,
        )
        Log.i(TAG, "Handled FCM event id=${event.notificationId} type=${event.notificationType} outcome=$outcome")
        if (outcome == UserNotificationManager.HandleOutcome.DISPLAYED ||
            outcome == UserNotificationManager.HandleOutcome.SKIPPED_ALREADY_DELIVERED ||
            outcome == UserNotificationManager.HandleOutcome.SKIPPED_ALREADY_READ ||
            outcome == UserNotificationManager.HandleOutcome.SUPPRESSED_VISIBLE_CHAT
        ) {
            UserNotificationSyncWorker.enqueueAck(applicationContext)
        }
    }

    companion object {
        private const val TAG = "AegisFcmService"
    }
}
