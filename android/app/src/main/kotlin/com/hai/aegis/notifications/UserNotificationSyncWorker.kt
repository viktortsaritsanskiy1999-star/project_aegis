package com.hai.aegis.notifications

import android.content.Context
import android.util.Log
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.Data
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.hai.aegis.auth.BackendAuthErrorKind
import com.hai.aegis.auth.NativeAuthCoordinator
import com.hai.aegis.auth.NativeAuthErrorClassifier
import com.hai.aegis.auth.NativeTokenResolution
import com.hai.aegis.wear.WearRelayStorage
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.nio.charset.StandardCharsets
import java.util.concurrent.TimeUnit

/**
 * NOTIF-01 — One-shot Network-Constrained WorkManager Worker (ZERO periodic polling, ZERO WakeLock, ZERO FGS).
 *
 * Handles:
 * 1. `register_token` — Registers/refreshes device FCM token with Backend using TECH-01A single-flight JWT refresh.
 * 2. `sync_pending`   — Fetches unacknowledged zero-PHI notification events on reconnect/boot/resume to recover
 *                       any notifications missed while offline, filtering out already-read & already-delivered items.
 * 3. `ack`            — Flushes pending delivery acknowledgements to Backend.
 */
class UserNotificationSyncWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val action = inputData.getString(KEY_ACTION) ?: ACTION_SYNC_PENDING
        val session = WearRelayStorage.readSessionBinding(applicationContext)
        if (session == null ||
            session.apiBaseUrl.isBlank() ||
            session.accessToken.isBlank() ||
            session.patientId.isBlank()
        ) {
            Log.i(TAG, "Skipping notification worker ($action): no bound session")
            return Result.success()
        }

        val pHash = UserNotificationStorage.patientHash(session.patientId)

        var activeToken = when (
            val initialAuth = NativeAuthCoordinator.resolveAccessTokenForWorker(
                context = applicationContext,
                expectedPatientId = session.patientId,
                fallbackAccessToken = session.accessToken,
                forceRefresh = false,
            )
        ) {
            is NativeTokenResolution.Ready -> initialAuth.state.accessToken
            is NativeTokenResolution.TransientUnavailable -> {
                Log.w(TAG, "Notification worker ($action) retrying: transient auth (${initialAuth.reason})")
                return Result.retry()
            }
            is NativeTokenResolution.SessionRevoked,
            is NativeTokenResolution.ReauthRequired,
            is NativeTokenResolution.SessionChanged,
            -> {
                Log.i(TAG, "Notification worker ($action) stopped: auth unavailable")
                return Result.success()
            }
        }

        suspend fun executeWithOneRefresh(
            requestFn: (String) -> HttpResp,
        ): HttpResp? {
            var resp = requestFn(activeToken)
            if (resp.code == 401 &&
                NativeAuthErrorClassifier.classifyResourceResponse(resp.code, resp.body) ==
                BackendAuthErrorKind.EXPIRED_ACCESS_TOKEN
            ) {
                when (
                    val refreshed = NativeAuthCoordinator.resolveAccessTokenForWorker(
                        context = applicationContext,
                        expectedPatientId = session.patientId,
                        fallbackAccessToken = "",
                        forceRefresh = true,
                        failedAccessToken = activeToken,
                    )
                ) {
                    is NativeTokenResolution.Ready -> {
                        activeToken = refreshed.state.accessToken
                        resp = requestFn(activeToken)
                    }
                    is NativeTokenResolution.TransientUnavailable -> return null
                    else -> return resp
                }
            }
            return resp
        }

        return when (action) {
            ACTION_REGISTER_TOKEN -> {
                val fcmToken = UserNotificationStorage.getLatestFcmToken(applicationContext)
                if (fcmToken.isNullOrBlank()) {
                    return Result.success()
                }
                if (UserNotificationStorage.isTokenAlreadyRegistered(applicationContext, pHash, fcmToken)) {
                    return Result.success()
                }
                val endpoint = "${session.apiBaseUrl}/api/v1/client/notifications/device-token"
                val bodyJson = JSONObject().apply {
                    put("fcm_token", fcmToken)
                    put("platform", "android")
                }.toString()
                val resp = executeWithOneRefresh { bearer ->
                    httpRequest("POST", endpoint, bearer, bodyJson)
                } ?: return Result.retry()

                when {
                    resp.code in 200..299 -> {
                        UserNotificationStorage.markTokenRegistered(applicationContext, pHash, fcmToken)
                        Log.i(TAG, "Registered Android FCM token with Backend")
                        Result.success()
                    }
                    resp.code == 0 || resp.code >= 500 -> Result.retry()
                    else -> Result.success()
                }
            }

            ACTION_ACK -> {
                val ok = flushPendingAcks(session.apiBaseUrl, pHash, ::executeWithOneRefresh)
                if (ok) Result.success() else Result.retry()
            }

            else -> {
                // ACTION_SYNC_PENDING: also register FCM token if pending, flush ACKs, then recover missed events
                val fcmToken = UserNotificationStorage.getLatestFcmToken(applicationContext)
                if (!fcmToken.isNullOrBlank() &&
                    !UserNotificationStorage.isTokenAlreadyRegistered(applicationContext, pHash, fcmToken)
                ) {
                    val regEndpoint = "${session.apiBaseUrl}/api/v1/client/notifications/device-token"
                    val regBody = JSONObject().apply {
                        put("fcm_token", fcmToken)
                        put("platform", "android")
                    }.toString()
                    val regResp = executeWithOneRefresh { bearer ->
                        httpRequest("POST", regEndpoint, bearer, regBody)
                    }
                    if (regResp != null && regResp.code in 200..299) {
                        UserNotificationStorage.markTokenRegistered(applicationContext, pHash, fcmToken)
                    }
                }

                val pendingEndpoint = "${session.apiBaseUrl}/api/v1/client/notifications/pending?limit=50"
                val resp = executeWithOneRefresh { bearer ->
                    httpRequest("GET", pendingEndpoint, bearer, null)
                } ?: return Result.retry()

                if (resp.code == 0 || resp.code >= 500) {
                    return Result.retry()
                }
                if (resp.code !in 200..299) {
                    return Result.success()
                }

                // Re-verify session did NOT change while GET was in flight
                val latestSession = WearRelayStorage.readSessionBinding(applicationContext)
                if (latestSession == null ||
                    UserNotificationStorage.patientHash(latestSession.patientId) != pHash
                ) {
                    return Result.success()
                }

                val parsed = resp.body?.let { runCatching { JSONObject(it) }.getOrNull() }
                val items = parsed?.optJSONArray("notifications")
                val processedIds = mutableListOf<String>()
                if (items != null) {
                    for (i in 0 until items.length()) {
                        val obj = items.optJSONObject(i) ?: continue
                        val ev = UserNotificationManager.IncomingUserNotification(
                            notificationId = obj.optString("notification_id", ""),
                            notificationType = obj.optString("notification_type", ""),
                            patientHash = obj.optString("patient_hash", ""),
                            cycleId = obj.optString("cycle_id", ""),
                            entityId = obj.optString("entity_id", ""),
                            chatId = obj.optString("chat_id", ""),
                            messageId = obj.optString("message_id", ""),
                            reportId = obj.optString("report_id", ""),
                            calendarWeek = if (!obj.isNull("calendar_week")) obj.optInt("calendar_week") else null,
                            calendarDay = if (!obj.isNull("calendar_day")) obj.optInt("calendar_day") else null,
                            sprintId = obj.optString("sprint_id", ""),
                            sprintNumber = if (!obj.isNull("sprint_number")) obj.optInt("sprint_number") else null,
                        )
                        val outcome = UserNotificationManager.handleIncomingNotificationEvent(
                            applicationContext,
                            ev,
                        )
                        if (outcome == UserNotificationManager.HandleOutcome.DISPLAYED ||
                            outcome == UserNotificationManager.HandleOutcome.SKIPPED_ALREADY_DELIVERED ||
                            outcome == UserNotificationManager.HandleOutcome.SKIPPED_ALREADY_READ ||
                            outcome == UserNotificationManager.HandleOutcome.SUPPRESSED_VISIBLE_CHAT
                        ) {
                            processedIds.add(ev.notificationId)
                        }
                    }
                }
                if (processedIds.isNotEmpty()) {
                    UserNotificationStorage.enqueuePendingAckIds(applicationContext, pHash, processedIds)
                }
                flushPendingAcks(session.apiBaseUrl, pHash, ::executeWithOneRefresh)
                Result.success()
            }
        }
    }

    private suspend fun flushPendingAcks(
        apiBaseUrl: String,
        patientHash: String,
        executor: suspend ((String) -> HttpResp) -> HttpResp?,
    ): Boolean {
        val pendingIds = UserNotificationStorage.peekPendingAckIds(applicationContext, patientHash)
        if (pendingIds.isEmpty()) return true
        val endpoint = "$apiBaseUrl/api/v1/client/notifications/ack"
        for (batch in chunkAckBatches(pendingIds)) {
            val bodyJson = JSONObject().apply {
                put("notification_ids", JSONArray(batch))
            }.toString()
            val resp = executor { bearer ->
                httpRequest("POST", endpoint, bearer, bodyJson)
            } ?: return false
            if (resp.code in 200..299) {
                UserNotificationStorage.removePendingAckIds(applicationContext, patientHash, batch)
            } else if (resp.code in 400..499) {
                return true
            } else {
                return false
            }
        }
        return true
    }

    private data class HttpResp(val code: Int, val body: String?)

    private fun httpRequest(
        method: String,
        urlString: String,
        accessToken: String,
        jsonBody: String?,
    ): HttpResp {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(urlString).openConnection() as HttpURLConnection).apply {
                requestMethod = method
                connectTimeout = 10_000
                readTimeout = 10_000
                setRequestProperty("Authorization", "Bearer $accessToken")
                setRequestProperty("Accept", "application/json")
                if (jsonBody != null) {
                    doOutput = true
                    setRequestProperty("Content-Type", "application/json; charset=utf-8")
                }
            }
            if (jsonBody != null) {
                OutputStreamWriter(conn.outputStream, StandardCharsets.UTF_8).use { writer ->
                    writer.write(jsonBody)
                    writer.flush()
                }
            }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val body = stream?.let {
                BufferedReader(InputStreamReader(it, StandardCharsets.UTF_8)).use { br ->
                    br.readText()
                }
            }
            HttpResp(code, body)
        } catch (e: Exception) {
            Log.w(TAG, "HTTP $method error: ${e.javaClass.simpleName}")
            HttpResp(0, null)
        } finally {
            conn?.disconnect()
        }
    }

    companion object {
        private const val TAG = "AegisUserNotifSync"
        private const val KEY_ACTION = "action"
        const val MAX_ACK_BATCH_SIZE = 100

        fun chunkAckBatches(ids: List<String>): List<List<String>> =
            ids.map { it.trim() }.filter { it.isNotEmpty() }.distinct().chunked(MAX_ACK_BATCH_SIZE)

        const val ACTION_REGISTER_TOKEN = "register_token"
        const val ACTION_SYNC_PENDING = "sync_pending"
        const val ACTION_ACK = "ack"

        private const val UNIQUE_WORK_REGISTER = "aegis_notif_register_token_v1"
        private const val UNIQUE_WORK_SYNC_PENDING = "aegis_notif_sync_pending_v1"
        private const val UNIQUE_WORK_ACK = "aegis_notif_ack_v1"

        private fun connectedConstraints(): Constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()

        fun enqueueTokenRegister(context: Context) {
            val req = OneTimeWorkRequestBuilder<UserNotificationSyncWorker>()
                .setConstraints(connectedConstraints())
                .setInputData(Data.Builder().putString(KEY_ACTION, ACTION_REGISTER_TOKEN).build())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 15, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                UNIQUE_WORK_REGISTER,
                ExistingWorkPolicy.REPLACE,
                req,
            )
        }

        fun enqueuePendingSync(context: Context) {
            val req = OneTimeWorkRequestBuilder<UserNotificationSyncWorker>()
                .setConstraints(connectedConstraints())
                .setInputData(Data.Builder().putString(KEY_ACTION, ACTION_SYNC_PENDING).build())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 15, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                UNIQUE_WORK_SYNC_PENDING,
                ExistingWorkPolicy.REPLACE,
                req,
            )
        }

        fun enqueueAck(context: Context) {
            val req = OneTimeWorkRequestBuilder<UserNotificationSyncWorker>()
                .setConstraints(connectedConstraints())
                .setInputData(Data.Builder().putString(KEY_ACTION, ACTION_ACK).build())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 15, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                UNIQUE_WORK_ACK,
                ExistingWorkPolicy.KEEP,
                req,
            )
        }

        fun cancelAll(context: Context) {
            val wm = WorkManager.getInstance(context.applicationContext)
            wm.cancelUniqueWork(UNIQUE_WORK_REGISTER)
            wm.cancelUniqueWork(UNIQUE_WORK_SYNC_PENDING)
            wm.cancelUniqueWork(UNIQUE_WORK_ACK)
        }
    }
}
