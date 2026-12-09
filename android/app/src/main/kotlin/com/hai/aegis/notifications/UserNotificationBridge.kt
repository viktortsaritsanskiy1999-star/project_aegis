package com.hai.aegis.notifications

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.util.Log
import com.google.firebase.FirebaseApp
import com.google.firebase.messaging.FirebaseMessaging
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel

/**
 * NOTIF-01 — Flutter <-> Android MethodChannel bridge (`com.hai.aegis/user_notifications`).
 */
class UserNotificationBridge(context: Context) {
    private val appContext = context.applicationContext
    private val mainHandler = Handler(Looper.getMainLooper())
    private var channel: MethodChannel? = null

    fun attachChannel(methodChannel: MethodChannel) {
        channel = methodChannel
        activeBridge = this
        methodChannel.setMethodCallHandler { call, result ->
            handleMethodCall(call, result)
        }
    }

    fun dispose() {
        if (activeBridge === this) {
            activeBridge = null
        }
        channel?.setMethodCallHandler(null)
        channel = null
    }

    private fun handleMethodCall(call: MethodCall, result: MethodChannel.Result) {
        when (call.method) {
            "getFcmToken" -> {
                try {
                    if (FirebaseApp.getApps(appContext).isEmpty()) {
                        FirebaseApp.initializeApp(appContext)
                    }
                    if (FirebaseApp.getApps(appContext).isEmpty()) {
                        result.success(null)
                        return
                    }
                    FirebaseMessaging.getInstance().token
                        .addOnSuccessListener { token ->
                            val clean = token?.trim().orEmpty()
                            if (clean.isNotEmpty()) {
                                UserNotificationStorage.saveLatestFcmToken(appContext, clean)
                            }
                            result.success(clean.ifEmpty { null })
                        }
                        .addOnFailureListener { exc ->
                            Log.w(TAG, "Failed to obtain FCM token: ${exc.javaClass.simpleName}")
                            result.success(UserNotificationStorage.getLatestFcmToken(appContext))
                        }
                } catch (e: Exception) {
                    Log.w(TAG, "FirebaseMessaging unavailable: ${e.javaClass.simpleName}")
                    result.success(null)
                }
            }

            "syncPendingNotifications" -> {
                UserNotificationSyncWorker.enqueuePendingSync(appContext)
                result.success(true)
            }

            "setActiveAthenaChat" -> {
                val patientId = call.argument<String>("patientId")
                val cycleId = call.argument<String>("cycleId")
                val chatId = call.argument<String>("chatId")
                UserNotificationStorage.setActiveVisibleChat(patientId, cycleId, chatId)
                result.success(true)
            }

            "markCuratorMessagesSeen" -> {
                val patientId = call.argument<String>("patientId")?.trim().orEmpty()
                val cycleId = call.argument<String>("cycleId")?.trim().orEmpty()
                val rawIds = call.argument<List<*>>("messageIds").orEmpty()
                val ids = rawIds.mapNotNull { it?.toString()?.trim() }.filter { it.isNotEmpty() }
                val cancelled = UserNotificationManager.cancelNotificationsForCuratorMessages(
                    context = appContext,
                    patientId = patientId,
                    cycleId = cycleId,
                    messageIds = ids,
                )
                result.success(cancelled)
            }

            "hydrateSeenCuratorMessages" -> {
                val patientId = call.argument<String>("patientId")?.trim().orEmpty()
                val cycleId = call.argument<String>("cycleId")?.trim().orEmpty()
                val rawIds = call.argument<List<*>>("messageIds").orEmpty()
                val ids = rawIds.mapNotNull { it?.toString()?.trim() }.filter { it.isNotEmpty() }
                if (patientId.isNotEmpty() && cycleId.isNotEmpty() && ids.isNotEmpty()) {
                    val pHash = UserNotificationStorage.patientHash(patientId)
                    UserNotificationStorage.recordSeenCuratorMessages(appContext, pHash, cycleId, ids)
                }
                result.success(true)
            }

            "markWellnessReportRead" -> {
                val patientId = call.argument<String>("patientId")?.trim().orEmpty()
                val cycleId = call.argument<String>("cycleId")?.trim().orEmpty()
                val reportId = call.argument<String>("reportId")?.trim().orEmpty()
                val week = call.argument<Int>("calendarWeek")
                val day = call.argument<Int>("calendarDay")
                val cancelled = UserNotificationManager.cancelNotificationForWellnessReport(
                    context = appContext,
                    patientId = patientId,
                    cycleId = cycleId,
                    reportId = reportId,
                    calendarWeek = week,
                    calendarDay = day,
                )
                result.success(cancelled)
            }

            "hydrateReadWellnessReports" -> {
                val patientId = call.argument<String>("patientId")?.trim().orEmpty()
                val cycleId = call.argument<String>("cycleId")?.trim().orEmpty()
                val rawIds = call.argument<List<*>>("reportIds").orEmpty()
                val ids = rawIds.mapNotNull { it?.toString()?.trim() }.filter { it.isNotEmpty() }
                if (patientId.isNotEmpty() && cycleId.isNotEmpty() && ids.isNotEmpty()) {
                    val pHash = UserNotificationStorage.patientHash(patientId)
                    UserNotificationStorage.recordReadWellnessReports(appContext, pHash, cycleId, ids)
                }
                result.success(true)
            }

            "cancelNotificationById" -> {
                val nid = call.argument<String>("notificationId")?.trim().orEmpty()
                if (nid.isNotEmpty()) {
                    UserNotificationManager.cancelNotificationById(appContext, nid)
                }
                result.success(true)
            }

            "consumePendingUserNotificationLink" -> {
                result.success(UserNotificationStorage.consumePendingNavLink(appContext))
            }

            "clearForPatientSwitchOrLogout" -> {
                UserNotificationSyncWorker.cancelAll(appContext)
                UserNotificationManager.dismissAllUserNotifications(appContext)
                result.success(true)
            }

            else -> result.notImplemented()
        }
    }

    companion object {
        private const val TAG = "AegisUserNotifBridge"
        const val CHANNEL_NAME = "com.hai.aegis/user_notifications"

        @Volatile
        private var activeBridge: UserNotificationBridge? = null

        fun notifyOpenUserNotificationLink(payloadJson: String): Boolean {
            val bridge = activeBridge ?: return false
            val ch = bridge.channel ?: return false
            bridge.mainHandler.post {
                try {
                    ch.invokeMethod("onOpenUserNotificationLink", payloadJson)
                } catch (_: Exception) {
                }
            }
            return true
        }
    }
}
