package com.hai.aegis.wear

import android.content.Context
import android.os.Handler
import android.os.Looper
import androidx.work.WorkManager
import com.hai.aegis.auth.NativeAuthCoordinator
import com.hai.aegis.notifications.UserNotificationManager
import com.hai.aegis.notifications.UserNotificationSyncWorker
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject

/**
 * Flutter <-> Android MethodChannel bridge (`com.hai.aegis/wear_transport`) for S4-B.
 */
class WearDataLayerBridge(context: Context) {
    private val appContext = context.applicationContext
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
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
        scope.cancel()
    }

    private fun handleMethodCall(call: MethodCall, result: MethodChannel.Result) {
        when (call.method) {
            "getTransportStatus" -> {
                scope.launch {
                    val status = WearDataLayerClient.getTransportStatus(appContext)
                    mainHandler.post { result.success(status) }
                }
            }
            "bindPatientRelay" -> {
                val patientId = call.argument<String>("patientId")?.trim().orEmpty()
                val apiBaseUrl = call.argument<String>("apiBaseUrl")?.trim().orEmpty()
                val accessToken = call.argument<String>("accessToken")?.trim().orEmpty()
                val cycleId = call.argument<String>("cycleId")?.trim().orEmpty()
                if (patientId.isEmpty()) {
                    result.error("INVALID_PATIENT", "patientId is required", null)
                    return
                }
                scope.launch {
                    val bindRes = WearRelayStorage.bindPatientRelayWithDetails(
                        context = appContext,
                        patientId = patientId,
                        apiBaseUrl = apiBaseUrl,
                        accessToken = accessToken,
                        cycleId = cycleId,
                    )
                    if (bindRes.patientChanged) {
                        // HR-03A (G-07): Patient switch MUST cancel prior scheduler, WorkManager jobs,
                        // notifications, and pass revoked target_patient_hash to Watch reset.
                        PhoneWatchFlushScheduler.cancelSchedule(appContext)
                        PhoneNotificationManager.dismissAllScenarioNotifications(appContext)
                        UserNotificationSyncWorker.cancelAll(appContext)
                        UserNotificationManager.dismissAllUserNotifications(appContext)
                        PhoneDirectiveSyncWorker.cancelAll(appContext)
                        val wm = WorkManager.getInstance(appContext)
                        wm.cancelUniqueWork("aegis_wear_bg_upload_v1")
                        wm.cancelAllWorkByTag(PhoneWorkoutReplyWorker.WORK_TAG)
                        wm.cancelAllWorkByTag(PhoneWorkoutFinishWorker.WORK_TAG)
                        val resetExtra = bindRes.previousPatientHash?.let {
                            JSONObject().put("target_patient_hash", it)
                        }
                        WearDataLayerClient.sendCommand(
                            context = appContext,
                            commandType = "RESET_PATIENT_BINDING",
                            extraPayload = resetExtra,
                        )
                    } else if (bindRes.cycleChanged) {
                        // HR-03A (G-04 / §4): Same-patient NEO cycle switch MUST stop old cycle monitoring,
                        // dismiss old notifications, and stop Watch HR before new cycle directive is synced.
                        PhoneWatchFlushScheduler.cancelSchedule(appContext)
                        PhoneNotificationManager.dismissAllScenarioNotifications(appContext)
                        UserNotificationManager.dismissAllUserNotifications(appContext)
                        PhoneDirectiveSyncWorker.cancelAwaitingAthenaCheck(appContext)
                        WorkManager.getInstance(appContext).cancelAllWorkByTag(PhoneWorkoutReplyWorker.WORK_TAG)
                        WorkManager.getInstance(appContext).cancelAllWorkByTag(PhoneWorkoutFinishWorker.WORK_TAG)
                        val stopExtra = if (cycleId.isNotEmpty()) JSONObject().put("cycle_id", cycleId) else null
                        WearDataLayerClient.sendCommand(
                            context = appContext,
                            commandType = "STOP_HR_MONITORING",
                            ttlSeconds = 600,
                            extraPayload = stopExtra,
                        )
                    }
                    // If encrypted background records were already waiting before cycle/token became ready, upload now
                    if (WearRelayStorage.getPendingBackgroundUploadCount(appContext) > 0) {
                        WearBackgroundUploadWorker.enqueue(appContext)
                    }
                    // A-6/B-3: Also re-enqueue any pending auth-retry/retry-pending YES/NO replies once session is bound
                    for (rec in WearRelayStorage.listPendingRetryWorkoutConfirmations(appContext)) {
                        val reqId = rec.optString("request_id", "").trim()
                        val epId = rec.optString("episode_id", "").trim()
                        val hasDecision = rec.has("answered_is_workout") || rec.has("pending_is_workout")
                        if (reqId.isNotEmpty() && epId.isNotEmpty() && hasDecision) {
                            val isWorkout = if (rec.has("answered_is_workout")) {
                                rec.optBoolean("answered_is_workout", false)
                            } else {
                                rec.optBoolean("pending_is_workout", false)
                            }
                            val surface = rec.optString("answered_surface", "").ifBlank {
                                rec.optString("reply_surface", "phone_notification").ifBlank { "phone_notification" }
                            }
                            PhoneWorkoutReplyWorker.enqueue(
                                context = appContext,
                                requestId = reqId,
                                episodeId = epId,
                                isWorkout = isWorkout,
                                surface = surface,
                                expiresAtUtcMs = rec.optLong("expires_at_utc_ms", 0L),
                            )
                        }
                    }
                    for (finRec in WearRelayStorage.listPendingRetryWorkoutFinishes(appContext)) {
                        val sid = finRec.optString("session_id", "").trim()
                        val cid = finRec.optNonNullString("cycle_id")
                        val idem = finRec.optString("idempotency_key", "").trim().ifBlank { "wf_$sid" }
                        if (sid.isNotEmpty()) {
                            PhoneWorkoutFinishWorker.enqueue(
                                context = appContext,
                                sessionId = sid,
                                cycleId = cid,
                                idempotencyKey = idem,
                            )
                        }
                    }
                    // NOTIF-01: Ensure any pending FCM token registers once authenticated relay session is bound
                    if (accessToken.isNotEmpty()) {
                        UserNotificationSyncWorker.enqueueTokenRegister(appContext)
                    }
                    mainHandler.post {
                        result.success(
                            mapOf(
                                "bound" to true,
                                "patientChanged" to bindRes.patientChanged,
                                "cycleChanged" to bindRes.cycleChanged,
                                "patientHash" to WearRelayStorage.getBoundPatientHash(appContext),
                            )
                        )
                    }
                }
            }
            "clearPatientRelay" -> {
                scope.launch {
                    val prevHash = WearRelayStorage.getBoundPatientHash(appContext)
                    val prevPatientId = WearRelayStorage.readSessionBinding(appContext)?.patientId
                    // HR-03A (G-07): Cancel all background workers BEFORE clearing tokens/relay
                    // so no in-flight upload/directive/reply worker can re-arm monitoring.
                    PhoneDirectiveSyncWorker.cancelAll(appContext)
                    val wm = WorkManager.getInstance(appContext)
                    wm.cancelUniqueWork("aegis_wear_bg_upload_v1")
                    wm.cancelAllWorkByTag(PhoneWorkoutReplyWorker.WORK_TAG)
                    wm.cancelAllWorkByTag(PhoneWorkoutFinishWorker.WORK_TAG)
                    PhoneWatchFlushScheduler.cancelSchedule(appContext)
                    PhoneNotificationManager.dismissAllScenarioNotifications(appContext)
                    UserNotificationSyncWorker.cancelAll(appContext)
                    UserNotificationManager.dismissAllUserNotifications(appContext)
                    // TECH-01A (R-A6a #2): On confirmed server-side revocation, preserve isolated
                    // unuploaded Watch telemetry in WearRelayStorage AND NativeAuthCoordinator's
                    // revocation proof (`lastRevokedRefreshTokenHash`), clear only cached access
                    // token, and send STOP_HR_MONITORING (NEVER wipe queue or RESET_PATIENT_BINDING).
                    if (NativeAuthCoordinator.isConfirmedSessionRevoked(appContext)) {
                        if (!prevPatientId.isNullOrBlank()) {
                            WearRelayStorage.clearAccessTokenForSameSession(appContext, prevPatientId)
                        }
                        WearDataLayerClient.sendCommand(
                            context = appContext,
                            commandType = "STOP_HR_MONITORING",
                            ttlSeconds = 600,
                        )
                        mainHandler.post { result.success(true) }
                        return@launch
                    }
                    WearRelayStorage.clearPatientRelay(appContext)
                    NativeAuthCoordinator.clearSession(appContext)
                    if (!prevHash.isNullOrBlank()) {
                        WearDataLayerClient.sendCommand(
                            context = appContext,
                            commandType = "RESET_PATIENT_BINDING",
                            explicitPatientHash = "",
                            extraPayload = JSONObject().put("target_patient_hash", prevHash),
                        )
                    }
                    mainHandler.post { result.success(true) }
                }
            }
            "sendCommand" -> {
                val commandType = call.argument<String>("commandType")?.trim().orEmpty()
                val cadenceSeconds = call.argument<Int>("cadenceSeconds") ?: 60
                val ttlSeconds = call.argument<Int>("ttlSeconds") ?: 300
                if (commandType.isEmpty()) {
                    result.error("INVALID_COMMAND", "commandType is required", null)
                    return
                }
                if (commandType == "START_HR_MONITORING") {
                    // HR-03A §3 (G-13): Direct START_HR_MONITORING is disabled; continuous HR monitoring
                    // and PhoneWatchFlushScheduler may ONLY be enabled via authoritative Backend directive.
                    result.success(
                        mapOf(
                            "sentViaMessage" to false,
                            "sentViaDataClient" to false,
                            "rejected" to "unauthorized_direct_start",
                        )
                    )
                    return
                }
                scope.launch {
                    when (commandType) {
                        "STOP_HR_MONITORING", "RESET_PATIENT_BINDING" -> {
                            PhoneWatchFlushScheduler.cancelSchedule(appContext)
                        }
                    }
                    val resp = WearDataLayerClient.sendCommand(
                        context = appContext,
                        commandType = commandType,
                        cadenceSeconds = cadenceSeconds,
                        ttlSeconds = ttlSeconds,
                    )
                    mainHandler.post { result.success(resp) }
                }
            }
            "drainReceivedBuffer" -> {
                val patientId = call.argument<String>("patientId")?.trim().orEmpty()
                if (patientId.isEmpty()) {
                    result.success(mapOf("snapshotSeq" to 0, "records" to emptyList<Map<String, Any?>>()))
                    return
                }
                scope.launch {
                    val snap = WearRelayStorage.peekRecordsForPatient(appContext, patientId)
                    val mapped = snap.records.map { jsonToMap(it) }
                    mainHandler.post {
                        result.success(
                            mapOf(
                                "snapshotSeq" to snap.snapshotSeq,
                                "rowIds" to snap.rowIds,
                                "records" to mapped,
                            )
                        )
                    }
                }
            }
            "acknowledgeReceivedBuffer" -> {
                val patientId = call.argument<String>("patientId")?.trim().orEmpty()
                val snapshotSeq = call.argument<Int>("snapshotSeq") ?: 0
                val rawRowIds = call.argument<List<*>>("rowIds")
                val rowIds = rawRowIds?.mapNotNull { (it as? Number)?.toLong() }
                scope.launch {
                    val ok = WearRelayStorage.acknowledgeRecordsForPatient(
                        context = appContext,
                        patientId = patientId,
                        snapshotSeq = snapshotSeq,
                        explicitRowIds = rowIds,
                    )
                    mainHandler.post { result.success(ok) }
                }
            }
            "applyBackendDirective" -> {
                val rawDirectiveJson = call.argument<String>("directiveJson")?.trim().orEmpty()
                if (rawDirectiveJson.isEmpty()) {
                    result.success(false)
                    return
                }
                scope.launch {
                    val ok = runCatching {
                        PhoneScenarioCoordinator.applyBackendDirective(
                            context = appContext,
                            directive = JSONObject(rawDirectiveJson),
                        )
                        true
                    }.getOrDefault(false)
                    mainHandler.post { result.success(ok) }
                }
            }
            "notifyWorkoutConfirmationResolved" -> {
                val requestId = call.argument<String>("requestId")?.trim().orEmpty()
                val isWorkout = call.argument<Boolean>("isWorkout") ?: false
                if (requestId.isEmpty()) {
                    result.success(false)
                    return
                }
                scope.launch {
                    PhoneScenarioCoordinator.notifyResolvedFromFlutter(
                        context = appContext,
                        requestId = requestId,
                        isWorkout = isWorkout,
                    )
                    mainHandler.post { result.success(true) }
                }
            }
            "consumePendingAthenaDeepLink" -> {
                scope.launch {
                    val payload = WearRelayStorage.consumePendingAthenaDeepLink(appContext)
                    mainHandler.post { result.success(payload) }
                }
            }
            "hasNotificationPermission" -> {
                result.success(PhoneNotificationManager.hasNotificationPermission(appContext))
            }
            else -> result.notImplemented()
        }
    }

    private fun pushToFlutter(method: String, arguments: Any?) {
        mainHandler.post {
            try {
                channel?.invokeMethod(method, arguments)
            } catch (_: Throwable) {
            }
        }
    }

    private fun jsonToMap(obj: JSONObject): Map<String, Any?> {
        val out = LinkedHashMap<String, Any?>()
        val keys = obj.keys()
        while (keys.hasNext()) {
            val k = keys.next()
            val v = obj.opt(k)
            out[k] = when (v) {
                JSONObject.NULL -> null
                is JSONObject -> jsonToMap(v)
                is JSONArray -> (0 until v.length()).map { idx ->
                    val elem = v.opt(idx)
                    if (elem == JSONObject.NULL) null else elem
                }
                else -> v
            }
        }
        return out
    }

    companion object {
        const val CHANNEL_NAME = "com.hai.aegis/wear_transport"

        @Volatile
        private var activeBridge: WearDataLayerBridge? = null

        @Volatile
        private var foregroundResumed: Boolean = false

        fun setForegroundResumed(resumed: Boolean) {
            foregroundResumed = resumed
        }

        fun isForegroundActive(): Boolean = activeBridge != null && foregroundResumed

        fun notifyTelemetryAvailable(addedCount: Int) {
            activeBridge?.pushToFlutter("onWatchTelemetryAvailable", mapOf("addedCount" to addedCount))
        }

        fun notifyMonitoringDirective(directiveJson: String) {
            activeBridge?.pushToFlutter("onBackendMonitoringDirective", mapOf("directiveJson" to directiveJson))
        }

        fun notifyRelayAuthRefreshNeeded() {
            activeBridge?.pushToFlutter("onRelayAuthRefreshNeeded", emptyMap<String, Any?>())
        }

        fun notifyCommandAck(rawAckJson: String) {
            activeBridge?.pushToFlutter("onWatchCommandAck", mapOf("ackJson" to rawAckJson))
        }

        fun notifyLiveBpm(
            rawLiveBpmJson: String,
            boundPatientId: String? = null,
            boundPatientHash: String? = null,
        ) {
            val payload = mutableMapOf<String, Any>("liveBpmJson" to rawLiveBpmJson)
            if (!boundPatientId.isNullOrBlank()) {
                payload["boundPatientId"] = boundPatientId
            }
            if (!boundPatientHash.isNullOrBlank()) {
                payload["boundPatientHash"] = boundPatientHash
            }
            activeBridge?.pushToFlutter("onWatchLiveBpm", payload)
        }

        fun notifyWatchConnectionChanged(connected: Boolean) {
            activeBridge?.pushToFlutter("onWatchConnectionChanged", mapOf("connected" to connected))
        }

        fun notifyWorkoutConfirmationDirective(directiveJson: String) {
            activeBridge?.pushToFlutter("onWorkoutConfirmationDirective", mapOf("directiveJson" to directiveJson))
        }

        fun notifyWorkoutConfirmationResolved(resolvedJson: String) {
            activeBridge?.pushToFlutter("onWorkoutConfirmationResolved", mapOf("resolvedJson" to resolvedJson))
        }

        fun notifyWorkoutConfirmationDismissed(requestId: String, resolution: String) {
            activeBridge?.pushToFlutter(
                "onWorkoutConfirmationDismissed",
                mapOf("requestId" to requestId, "resolution" to resolution),
            )
        }

        fun notifyOpenAthenaChatDeepLink(deepLinkJson: String): Boolean {
            val bridge = activeBridge ?: return false
            bridge.pushToFlutter("onOpenAthenaChatDeepLink", mapOf("deepLinkJson" to deepLinkJson))
            return true
        }
    }
}
