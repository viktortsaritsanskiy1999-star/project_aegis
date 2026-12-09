package com.hai.aegis.wear

import android.util.Log
import com.google.android.gms.wearable.CapabilityInfo
import com.google.android.gms.wearable.DataEvent
import com.google.android.gms.wearable.DataEventBuffer
import com.google.android.gms.wearable.DataMapItem
import com.google.android.gms.wearable.MessageEvent
import com.google.android.gms.wearable.WearableListenerService
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.nio.charset.StandardCharsets

/**
 * Phone-side Wear OS Data Layer listener.
 * Wakes natively when Galaxy Watch8 Classic sends live or batched sensor telemetry or
 * command ACKs over Bluetooth, even when BOTH phone and watch screens are off and AEGIS
 * is not open in the foreground.
 */
class AegisWearableListenerService : WearableListenerService() {
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    override fun onMessageReceived(messageEvent: MessageEvent) {
        val path = messageEvent.path
        val raw = String(messageEvent.data, StandardCharsets.UTF_8)
        when (path) {
            WearDataLayerClient.PATH_TELEMETRY_BATCH -> {
                handleTelemetryBatchPayload(raw, sourceNodeId = messageEvent.sourceNodeId)
            }
            WearDataLayerClient.PATH_LIVE_BPM -> {
                handleLiveBpmPayload(raw)
            }
            WearDataLayerClient.PATH_ACK_MESSAGE -> {
                handleCommandAckPayload(raw)
            }
            WearDataLayerClient.PATH_WORKOUT_REPLY_MESSAGE -> {
                handleWorkoutReplyPayload(raw, sourceNodeId = messageEvent.sourceNodeId)
            }
            WearDataLayerClient.PATH_WORKOUT_FINISH_MESSAGE -> {
                handleWorkoutFinishPayload(raw, sourceNodeId = messageEvent.sourceNodeId)
            }
            else -> super.onMessageReceived(messageEvent)
        }
    }

    override fun onDataChanged(dataEvents: DataEventBuffer) {
        for (event in dataEvents) {
            if (event.type != DataEvent.TYPE_CHANGED) continue
            val path = event.dataItem.uri.path ?: continue
            val payload = DataMapItem.fromDataItem(event.dataItem).dataMap
                .getString(WearDataLayerClient.DATA_KEY_PAYLOAD_JSON)
            if (payload.isNullOrBlank()) continue
            when {
                path.startsWith(WearDataLayerClient.PATH_TELEMETRY_PENDING_PREFIX) -> {
                    handleTelemetryBatchPayload(payload, sourceNodeId = null)
                }
                path.startsWith(WearDataLayerClient.PATH_ACK_DATA_PREFIX) -> {
                    handleCommandAckPayload(payload)
                }
                path == WearDataLayerClient.PATH_WORKOUT_REPLY_DATA -> {
                    handleWorkoutReplyPayload(payload, sourceNodeId = null)
                }
                path == WearDataLayerClient.PATH_WORKOUT_FINISH_DATA -> {
                    handleWorkoutFinishPayload(payload, sourceNodeId = null)
                }
            }
        }
    }

    override fun onCapabilityChanged(capabilityInfo: CapabilityInfo) {
        if (capabilityInfo.name == WearDataLayerClient.CAPABILITY_WATCH_SENSOR_NODE) {
            val connected = capabilityInfo.nodes.isNotEmpty()
            Log.i(TAG, "Watch sensor capability changed: connected=$connected (nodes=${capabilityInfo.nodes.size})")
            WearDataLayerBridge.notifyWatchConnectionChanged(connected)
            // HR-03A (G-05 / §5): On Watch reconnect, even when Flutter is closed (`activeBridge == null`),
            // clear stale directive signature and fetch LIVE authoritative Backend directive via WorkManager
            // so a rebooted/reconnected Watch recovers exact live state (Workout/Recovery/Mode 2/Normal)
            // and NEVER re-activates a completed cycle or revoked binding.
            if (connected) {
                val session = WearRelayStorage.readSessionBinding(applicationContext)
                if (session != null &&
                    session.apiBaseUrl.isNotBlank() &&
                    session.accessToken.isNotBlank() &&
                    session.cycleId.isNotBlank()
                ) {
                    WearRelayStorage.clearLastAppliedDirectiveSignature(applicationContext)
                    PhoneDirectiveSyncWorker.enqueueImmediateSync(
                        context = applicationContext,
                        reason = "watch_reconnected",
                        expectedCycleId = session.cycleId,
                    )
                }
            }
        }
    }

    override fun onDestroy() {
        serviceScope.cancel()
        super.onDestroy()
    }

    private fun handleLiveBpmPayload(rawJson: String) {
        val obj = try {
            JSONObject(rawJson)
        } catch (t: Throwable) {
            Log.w(TAG, "Ignoring malformed live BPM payload: ${t.message}")
            return
        }
        val boundSession = WearRelayStorage.readSessionBinding(applicationContext)
        val boundHash = boundSession?.patientHash?.trim().orEmpty()
        val boundPatientId = boundSession?.patientId?.trim().orEmpty()
        val payloadHash = obj.optNonNullString("patient_hash").orEmpty()
        if (boundHash.isEmpty() || boundPatientId.isEmpty() || payloadHash.isEmpty() || payloadHash != boundHash) {
            Log.w(TAG, "Dropping live BPM packet (missing or mismatched patient binding)")
            return
        }
        // HR-03: Ephemeral UI-only stream -> NEVER persisted to WearRelayStorage or uploaded to Backend.
        WearDataLayerBridge.notifyLiveBpm(
            rawLiveBpmJson = rawJson,
            boundPatientId = boundPatientId,
            boundPatientHash = boundHash,
        )
    }

    private fun handleTelemetryBatchPayload(rawJson: String, sourceNodeId: String?) {
        val receivedAtMs = System.currentTimeMillis()
        val obj = try {
            JSONObject(rawJson)
        } catch (t: Throwable) {
            Log.w(TAG, "Ignoring malformed watch telemetry batch: ${t.message}")
            return
        }
        val batchId = obj.optNonNullString("batch_id").orEmpty()
        val patientHash = obj.optNonNullString("patient_hash").orEmpty()
        val watchModel = obj.optNonNullString("watch_model").orEmpty()
        val sdkVersion = obj.optNonNullString("sdk_version") ?: "1.4.01.00"
        val sentAtMs = obj.optLong("sent_at_utc_ms", receivedAtMs)
        val batchDeliveryMode = obj.optNonNullString("delivery_mode")
        val monitoringMode = obj.optNonNullString("monitoring_mode")
        val plannedCadenceSec = if (obj.has("planned_cadence_seconds") && !obj.isNull("planned_cadence_seconds")) {
            obj.optInt("planned_cadence_seconds")
        } else {
            null
        }
        val activeSessionId = obj.optNonNullString("active_session_id")
        val scheduledFlushAtMs = if (obj.has("scheduled_flush_at_utc_ms") && !obj.isNull("scheduled_flush_at_utc_ms")) {
            obj.optLong("scheduled_flush_at_utc_ms")
        } else {
            null
        }
        val actualFlushAtMs = if (obj.has("actual_flush_at_utc_ms") && !obj.isNull("actual_flush_at_utc_ms")) {
            obj.optLong("actual_flush_at_utc_ms")
        } else {
            null
        }
        val schedulerDelayMs = if (obj.has("scheduler_delay_ms") && !obj.isNull("scheduler_delay_ms")) {
            obj.optLong("scheduler_delay_ms")
        } else {
            null
        }
        val sdkCallbackDelayMs = if (obj.has("sdk_callback_delay_ms") && !obj.isNull("sdk_callback_delay_ms")) {
            obj.optLong("sdk_callback_delay_ms")
        } else {
            null
        }
        val sdkFlushCompletedDelayMs = if (obj.has("sdk_flush_completed_delay_ms") && !obj.isNull("sdk_flush_completed_delay_ms")) {
            obj.optLong("sdk_flush_completed_delay_ms")
        } else {
            null
        }
        val flushCycleId = obj.optNonNullString("flush_cycle_id")
        val batchMedicalCycleId = obj.optNonNullString("medical_cycle_id")
        val sdkCallbackCount = if (obj.has("sdk_callback_count") && !obj.isNull("sdk_callback_count")) {
            obj.optInt("sdk_callback_count")
        } else {
            null
        }
        val watchDegradation = obj.optJSONObject("queue_degradation")
        val watchCounters = obj.optJSONObject("pipeline_counters")
        val watchSchedulerDiagnostics = obj.optJSONObject("scheduler_diagnostics")
        val recArr = obj.optJSONArray("records") ?: return
        val records = mutableListOf<JSONObject>()
        for (i in 0 until recArr.length()) {
            recArr.optJSONObject(i)?.let(records::add)
        }
        if (records.isEmpty()) return

        val addedCount = WearRelayStorage.appendIncomingBatch(
            context = applicationContext,
            batchId = batchId,
            batchPatientHash = patientHash,
            watchModel = watchModel,
            sdkVersion = sdkVersion,
            sentAtUtcMs = sentAtMs,
            receivedAtUtcMs = receivedAtMs,
            records = records,
            batchDeliveryMode = batchDeliveryMode,
            monitoringMode = monitoringMode,
            plannedCadenceSeconds = plannedCadenceSec,
            activeSessionId = activeSessionId,
            scheduledFlushAtUtcMs = scheduledFlushAtMs,
            actualFlushAtUtcMs = actualFlushAtMs,
            schedulerDelayMs = schedulerDelayMs,
            sdkCallbackDelayMs = sdkCallbackDelayMs,
            sdkFlushCompletedDelayMs = sdkFlushCompletedDelayMs,
            flushCycleId = flushCycleId,
            sdkCallbackCount = sdkCallbackCount,
            watchQueueDegradation = watchDegradation,
            watchPipelineCounters = watchCounters,
            watchSchedulerDiagnostics = watchSchedulerDiagnostics,
            batchMedicalCycleId = batchMedicalCycleId,
        )

        val ackStatus = if (addedCount < 0) "rejected_patient_mismatch" else "received"
        if (batchId.isNotEmpty()) {
            serviceScope.launch {
                WearDataLayerClient.sendTelemetryAck(
                    context = applicationContext,
                    targetNodeId = sourceNodeId,
                    batchId = batchId,
                    status = ackStatus,
                )
            }
        }

        if (addedCount > 0) {
            Log.i(
                TAG,
                "Stored $addedCount watch telemetry records from batch $batchId (cycle=$flushCycleId watch=$watchModel)",
            )
            // HR-02A Single Owner: Native WearBackgroundUploadWorker is the sole HTTP uploader for
            // Wear telemetry. Flutter is notified ONLY after Backend confirms persistence (HTTP 2xx),
            // completely eliminating Native/Flutter upload races and SharedPreferences rewrite storms.
            WearBackgroundUploadWorker.enqueue(applicationContext)
        } else if (addedCount < 0) {
            Log.w(TAG, "Rejected watch batch $batchId due to patient binding mismatch or unbound relay")
        }
    }

    private fun handleCommandAckPayload(rawJson: String) {
        val obj = try {
            JSONObject(rawJson)
        } catch (_: Throwable) {
            return
        }
        WearRelayStorage.recordIncomingAck(applicationContext, obj)
        val cmdId = obj.optString("command_id", "").trim()
        val cmdType = obj.optString("command_type", "").trim()
        val ackStatus = obj.optString("status", "").trim()
        // TECH-01A TASK B: Promote directive signature ONLY when Watch confirms `status == "applied"`,
        // and clear cache on `fgs_start_blocked` / `rejected_*` / `error` so subsequent syncs re-deliver.
        WearRelayStorage.reconcileDirectiveAck(
            context = applicationContext,
            commandId = cmdId,
            commandType = cmdType,
            status = ackStatus,
        )
        Log.i(
            TAG,
            "Watch ACK [$cmdType] id=$cmdId status=$ackStatus " +
                "hr=${obj.optBoolean("hr_active")} spo2=${obj.optBoolean("spo2_active")} " +
                "screen=${obj.optBoolean("screen_interactive")} detail=${obj.optString("detail")}"
        )
        WearDataLayerBridge.notifyCommandAck(rawJson)
    }

    private fun handleWorkoutReplyPayload(rawJson: String, sourceNodeId: String?) {
        val obj = try {
            JSONObject(rawJson)
        } catch (t: Throwable) {
            Log.w(TAG, "Ignoring malformed watch workout reply: ${t.message}")
            return
        }
        val requestId = obj.optString("request_id", "").trim()
        val episodeId = obj.optString("episode_id", "").trim()
        val isWorkout = obj.optBoolean("is_workout", false)
        val replyHash = obj.optString("patient_hash", "").trim()
        val expiresAtMs = obj.optLong("expires_at_utc_ms", 0L)
        if (requestId.isEmpty() || episodeId.isEmpty()) return

        // P0-3: Fail-closed patient isolation — reject blank OR mismatched patient_hash!
        val boundHash = WearRelayStorage.getBoundPatientHash(applicationContext)
        if (boundHash.isNullOrBlank() || replyHash.isBlank() || replyHash != boundHash) {
            Log.w(TAG, "Rejecting unbound/cross-patient watch workout reply $requestId")
            serviceScope.launch {
                WearDataLayerClient.sendWorkoutReplyAck(
                    context = applicationContext,
                    targetNodeId = sourceNodeId,
                    requestId = requestId,
                    status = "error",
                    detail = "Patient session mismatch on phone.",
                )
            }
            return
        }

        Log.i(TAG, "Received Wear OS workout reply ($requestId, isWorkout=$isWorkout)")
        serviceScope.launch {
            PhoneScenarioCoordinator.handleWorkoutConfirmationReply(
                context = applicationContext,
                requestId = requestId,
                episodeId = episodeId,
                isWorkout = isWorkout,
                surface = "wear_notification",
                sourceNodeId = sourceNodeId,
                explicitExpiresAtMs = expiresAtMs,
            )
        }
    }

    private fun handleWorkoutFinishPayload(rawJson: String, sourceNodeId: String?) {
        val obj = try {
            JSONObject(rawJson)
        } catch (t: Throwable) {
            Log.w(TAG, "Ignoring malformed watch workout finish payload: ${t.message}")
            return
        }
        val sessionId = obj.optNonNullString("session_id").orEmpty()
        val cycleId = obj.optNonNullString("cycle_id")
        val idempotencyKey = obj.optNonNullString("idempotency_key") ?: "wf_$sessionId"
        val payloadHash = obj.optNonNullString("patient_hash").orEmpty()
        if (sessionId.isEmpty()) return

        // Fail-closed patient isolation: reject blank OR mismatched patient_hash!
        val boundHash = WearRelayStorage.getBoundPatientHash(applicationContext)
        if (boundHash.isNullOrBlank() || payloadHash.isBlank() || payloadHash != boundHash) {
            Log.w(TAG, "Rejecting unbound/cross-patient watch workout finish ($sessionId)")
            serviceScope.launch {
                WearDataLayerClient.sendWorkoutFinishAck(
                    context = applicationContext,
                    targetNodeId = sourceNodeId,
                    sessionId = sessionId,
                    status = "rejected",
                    detail = "Patient session mismatch on phone.",
                )
            }
            return
        }

        Log.i(TAG, "Received Wear OS workout finish request (session=$sessionId, cycle=$cycleId)")
        serviceScope.launch {
            PhoneScenarioCoordinator.handleWorkoutFinishRequest(
                context = applicationContext,
                sessionId = sessionId,
                cycleId = cycleId,
                idempotencyKey = idempotencyKey,
                sourceNodeId = sourceNodeId,
            )
        }
    }

    companion object {
        private const val TAG = "AegisPhoneWearListener"
    }
}
