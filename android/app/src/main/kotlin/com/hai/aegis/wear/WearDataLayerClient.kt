package com.hai.aegis.wear

import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.util.Log
import com.google.android.gms.common.ConnectionResult
import com.google.android.gms.common.GoogleApiAvailability
import com.google.android.gms.wearable.CapabilityClient
import com.google.android.gms.wearable.PutDataMapRequest
import com.google.android.gms.wearable.Wearable
import kotlinx.coroutines.tasks.await
import org.json.JSONObject
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import java.util.UUID

/**
 * Shared Wear OS Data Layer client on the Smartphone (`:app`).
 */
object WearDataLayerClient {
    private const val TAG = "AegisPhoneWearClient"

    const val CAPABILITY_WATCH_SENSOR_NODE = "aegis_wear_sensor_node_v1"
    const val PATH_COMMAND_MESSAGE = "/aegis/s4b/command"
    const val PATH_COMMAND_STATE = "/aegis/s4b/command_state"
    const val PATH_TELEMETRY_ACK = "/aegis/s4b/telemetry_ack"
    const val PATH_WORKOUT_REPLY_ACK = "/aegis/s4b/workout_reply_ack"
    const val PATH_WORKOUT_FINISH_ACK = "/aegis/s4b/workout_finish_ack"
    const val PATH_ACK_MESSAGE = "/aegis/s4b/ack"
    const val PATH_ACK_DATA_PREFIX = "/aegis/s4b/ack_state/"
    const val PATH_TELEMETRY_BATCH = "/aegis/s4b/telemetry_batch"
    const val PATH_TELEMETRY_PENDING_PREFIX = "/aegis/s4b/telemetry_pending/"
    const val PATH_LIVE_BPM = "/aegis/s4b/live_bpm"
    const val PATH_WORKOUT_REPLY_MESSAGE = "/aegis/s4b/workout_reply"
    const val PATH_WORKOUT_REPLY_DATA = "/aegis/s4b/workout_reply_state/latest"
    const val PATH_WORKOUT_FINISH_MESSAGE = "/aegis/s4b/workout_finish"
    const val PATH_WORKOUT_FINISH_DATA = "/aegis/s4b/workout_finish_state/latest"
    const val DATA_KEY_PAYLOAD_JSON = "payload_json"
    const val DATA_KEY_UPDATED_AT_MS = "updated_at_ms"

    suspend fun getTransportStatus(context: Context): Map<String, Any?> {
        val appContext = context.applicationContext
        val gmsStatus = GoogleApiAvailability.getInstance().isGooglePlayServicesAvailable(appContext)
        val gmsAvailable = gmsStatus == ConnectionResult.SUCCESS

        var connectedNodes: List<Map<String, Any?>> = emptyList()
        var capableNodes: List<Map<String, Any?>> = emptyList()
        var transportError: String? = null

        if (gmsAvailable) {
            try {
                val nodes = Wearable.getNodeClient(appContext).connectedNodes.await()
                connectedNodes = nodes.map { n ->
                    mapOf(
                        "id" to n.id,
                        "displayName" to n.displayName,
                        "isNearby" to n.isNearby,
                    )
                }
                val cap = Wearable.getCapabilityClient(appContext)
                    .getCapability(CAPABILITY_WATCH_SENSOR_NODE, CapabilityClient.FILTER_REACHABLE)
                    .await()
                capableNodes = cap.nodes.map { n ->
                    mapOf(
                        "id" to n.id,
                        "displayName" to n.displayName,
                        "isNearby" to n.isNearby,
                    )
                }
            } catch (t: Throwable) {
                transportError = t.message ?: t.javaClass.simpleName
                Log.w(TAG, "Unable to query Wear Data Layer nodes: $transportError")
            }
        }

        val recentAcks = WearRelayStorage.getRecentAcks(appContext).map { it.toString() }
        val lastTelemetryMs = WearRelayStorage.getLastTelemetryReceivedMs(appContext)
        val diagJson = WearRelayStorage.getPipelineDiagnosticsJson(appContext)
        val degJson = WearRelayStorage.getDegradationStateJson(appContext)

        return mapOf(
            "available" to gmsAvailable,
            "applicationId" to appContext.packageName,
            "signingCertSha256" to readAppSigningSha256(appContext),
            "connectedWatchNodes" to connectedNodes,
            "capableWatchNodes" to capableNodes,
            "watchLiveConnected" to capableNodes.isNotEmpty(),
            "boundPatientHash" to WearRelayStorage.getBoundPatientHash(appContext),
            "bufferedRecordCount" to WearRelayStorage.getBufferedRecordCount(appContext),
            "pendingBackgroundUploadCount" to WearRelayStorage.getPendingBackgroundUploadCount(appContext),
            "monitoringDegraded" to (degJson.optBoolean("monitoring_degraded", false) || diagJson.optBoolean("scheduler_degraded", false)),
            "schedulerDegraded" to diagJson.optBoolean("scheduler_degraded", false),
            "schedulerDegradationReason" to diagJson.optNonNullString("scheduler_degradation_reason"),
            "queueDegradationJson" to if (degJson.length() > 0) degJson.toString() else null,
            "pipelineDiagnosticsJson" to if (diagJson.length() > 0) diagJson.toString() else null,
            "lastTelemetryReceivedUtcMs" to if (lastTelemetryMs > 0L) lastTelemetryMs else null,
            "lastWatchModel" to WearRelayStorage.getLastWatchModel(appContext),
            "recentAcksJson" to recentAcks,
            "error" to transportError,
        )
    }

    suspend fun sendCommand(
        context: Context,
        commandType: String,
        cadenceSeconds: Int = 60,
        ttlSeconds: Int = 300,
        explicitPatientHash: String? = null,
        extraPayload: JSONObject? = null,
    ): Map<String, Any?> {
        val appContext = context.applicationContext
        val nowMs = System.currentTimeMillis()
        val patientHash = explicitPatientHash ?: WearRelayStorage.getBoundPatientHash(appContext).orEmpty()
        val commandId = "cmd_${UUID.randomUUID().toString().replace("-", "").take(16)}"
        val seq = WearRelayStorage.nextCommandSeq(appContext)
        val payload = JSONObject().apply {
            put("schema_version", 1)
            put("command_id", commandId)
            put("command_seq", seq)
            put("command_type", commandType)
            put("patient_hash", patientHash)
            put("issued_at_utc_ms", nowMs)
            put("expires_at_utc_ms", nowMs + (ttlSeconds.coerceIn(30, 3600) * 1000L))
            put("cadence_seconds", cadenceSeconds.coerceIn(15, 600))
            if (extraPayload != null) {
                put("extra_payload", extraPayload)
            }
        }.toString()
        val bytes = payload.toByteArray(StandardCharsets.UTF_8)

        var sentViaMessage = false
        var sentViaDataClient = false
        var targetNodeId: String? = null
        var errorMsg: String? = null

        try {
            val cap = Wearable.getCapabilityClient(appContext)
                .getCapability(CAPABILITY_WATCH_SENSOR_NODE, CapabilityClient.FILTER_REACHABLE)
                .await()
            val target = cap.nodes.firstOrNull { it.isNearby }
                ?: cap.nodes.firstOrNull()
                ?: Wearable.getNodeClient(appContext).connectedNodes.await().firstOrNull()

            if (target != null) {
                targetNodeId = target.id
                Wearable.getMessageClient(appContext)
                    .sendMessage(target.id, PATH_COMMAND_MESSAGE, bytes)
                    .await()
                sentViaMessage = true
                Log.i(TAG, "Sent command $commandType ($commandId, seq=$seq) via MessageClient to ${target.displayName}")
            }
        } catch (t: Throwable) {
            errorMsg = t.message ?: t.javaClass.simpleName
            Log.w(TAG, "MessageClient sendCommand($commandType) failed: $errorMsg")
        }

        // P1-5 / HR-02B: Persist stateful commands under distinct per-category DataClient URIs so
        // workout confirmation / SpO2 / monitoring mode commands NEVER overwrite each other offline.
        // Ephemeral commands (`FLUSH_HR`, `PING_STATUS`) MUST NOT fall back to DataClient so an
        // offline FLUSH_HR tick can never clobber a pending SET_MONITORING_MODE / STOP_HR_MONITORING.
        val isStateful = commandType in setOf(
            "START_HR_MONITORING",
            "STOP_HR_MONITORING",
            "RESET_PATIENT_BINDING",
            "SET_MONITORING_MODE",
        )
        val isEphemeral = commandType in setOf(
            "FLUSH_HR",
            "PING_STATUS",
            "POLL_LIVE_BPM",
            "STOP_LIVE_BPM",
        )
        // HR-03A (HIGH-1): RESET_PATIENT_BINDING uses its OWN dedicated DataClient URI
        // (`$PATH_COMMAND_STATE/binding_reset`) so a subsequent offline Patient B `/mode`
        // command can NEVER overwrite a pending Patient A reset DataItem before Watch reconnects.
        val dataStatePath = when (commandType) {
            "RESET_PATIENT_BINDING" -> "$PATH_COMMAND_STATE/binding_reset"
            "SHOW_WORKOUT_CONFIRMATION", "DISMISS_WORKOUT_CONFIRMATION" -> "$PATH_COMMAND_STATE/workout_confirm"
            "MEASURE_SPO2", "CANCEL_SPO2" -> "$PATH_COMMAND_STATE/spo2"
            else -> "$PATH_COMMAND_STATE/mode"
        }
        if (isStateful || (!sentViaMessage && !isEphemeral)) {
            try {
                val dataClient = Wearable.getDataClient(appContext)
                if (commandType == "RESET_PATIENT_BINDING") {
                    // Clear stale prior-patient `/mode`, `/workout_confirm`, and `/spo2` DataItems
                    // so Watch cannot replay revoked commands after applying the reset.
                    listOf(
                        "$PATH_COMMAND_STATE/mode",
                        "$PATH_COMMAND_STATE/workout_confirm",
                        "$PATH_COMMAND_STATE/spo2",
                    ).forEach { stalePath ->
                        runCatching {
                            val staleUri = android.net.Uri.Builder()
                                .scheme(com.google.android.gms.wearable.PutDataRequest.WEAR_URI_SCHEME)
                                .path(stalePath)
                                .build()
                            dataClient.deleteDataItems(staleUri).await()
                        }
                    }
                }
                val req = PutDataMapRequest.create(dataStatePath).apply {
                    dataMap.putString(DATA_KEY_PAYLOAD_JSON, payload)
                    dataMap.putLong(DATA_KEY_UPDATED_AT_MS, nowMs)
                }.asPutDataRequest().setUrgent()
                dataClient.putDataItem(req).await()
                sentViaDataClient = true
            } catch (t: Throwable) {
                if (errorMsg == null) errorMsg = t.message ?: t.javaClass.simpleName
                Log.w(TAG, "DataClient mirror for $commandType ($dataStatePath) failed: ${t.message}")
            }
        }

        return mapOf(
            "commandId" to commandId,
            "commandSeq" to seq,
            "commandType" to commandType,
            "sent" to (sentViaMessage || sentViaDataClient),
            "sentViaMessage" to sentViaMessage,
            "sentViaDataClient" to sentViaDataClient,
            "targetNodeId" to targetNodeId,
            "error" to errorMsg,
        )
    }

    suspend fun sendTelemetryAck(
        context: Context,
        targetNodeId: String?,
        batchId: String,
        status: String,
    ) {
        val appContext = context.applicationContext
        val payload = JSONObject().apply {
            put("batch_id", batchId)
            put("status", status)
            put("acked_at_utc_ms", System.currentTimeMillis())
        }.toString().toByteArray(StandardCharsets.UTF_8)

        try {
            val resolvedNodeId = targetNodeId
                ?: Wearable.getNodeClient(appContext).connectedNodes.await().firstOrNull()?.id
                ?: return
            Wearable.getMessageClient(appContext)
                .sendMessage(resolvedNodeId, PATH_TELEMETRY_ACK, payload)
                .await()
        } catch (t: Throwable) {
            Log.w(TAG, "Failed to send telemetry ACK for batch $batchId: ${t.message}")
        }
    }

    suspend fun sendWorkoutReplyAck(
        context: Context,
        targetNodeId: String?,
        requestId: String,
        status: String,
        detail: String,
        episodeId: String? = null,
        emergencyChatId: String? = null,
    ) {
        val appContext = context.applicationContext
        val payload = JSONObject().apply {
            put("request_id", requestId)
            put("status", status)
            put("detail", detail)
            if (!episodeId.isNullOrBlank()) put("episode_id", episodeId)
            if (!emergencyChatId.isNullOrBlank()) put("emergency_chat_id", emergencyChatId)
            put("acked_at_utc_ms", System.currentTimeMillis())
        }.toString().toByteArray(StandardCharsets.UTF_8)

        try {
            val resolvedNodeId = targetNodeId
                ?: Wearable.getCapabilityClient(appContext)
                    .getCapability(CAPABILITY_WATCH_SENSOR_NODE, CapabilityClient.FILTER_REACHABLE)
                    .await()
                    .nodes
                    .firstOrNull()?.id
                ?: Wearable.getNodeClient(appContext).connectedNodes.await().firstOrNull()?.id
                ?: return
            Wearable.getMessageClient(appContext)
                .sendMessage(resolvedNodeId, PATH_WORKOUT_REPLY_ACK, payload)
                .await()
            Log.i(TAG, "Sent workout reply ACK ($requestId, status=$status) to watch node $resolvedNodeId")
        } catch (t: Throwable) {
            Log.w(TAG, "Failed to send workout reply ACK for $requestId: ${t.message}")
        }
    }

    suspend fun sendWorkoutFinishAck(
        context: Context,
        targetNodeId: String?,
        sessionId: String,
        status: String,
        detail: String,
    ) {
        val appContext = context.applicationContext
        val payload = JSONObject().apply {
            put("session_id", sessionId)
            put("status", status)
            put("detail", detail)
            put("acked_at_utc_ms", System.currentTimeMillis())
        }.toString().toByteArray(StandardCharsets.UTF_8)

        try {
            val resolvedNodeId = targetNodeId
                ?: Wearable.getCapabilityClient(appContext)
                    .getCapability(CAPABILITY_WATCH_SENSOR_NODE, CapabilityClient.FILTER_REACHABLE)
                    .await()
                    .nodes
                    .firstOrNull()?.id
                ?: Wearable.getNodeClient(appContext).connectedNodes.await().firstOrNull()?.id
                ?: return
            Wearable.getMessageClient(appContext)
                .sendMessage(resolvedNodeId, PATH_WORKOUT_FINISH_ACK, payload)
                .await()
            Log.i(TAG, "Sent workout finish ACK ($sessionId, status=$status) to watch node $resolvedNodeId")
        } catch (t: Throwable) {
            Log.w(TAG, "Failed to send workout finish ACK for $sessionId: ${t.message}")
        }
    }

    private fun readAppSigningSha256(context: Context): String? {
        return try {
            val pm = context.packageManager
            val certBytes = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                val info = pm.getPackageInfo(context.packageName, PackageManager.GET_SIGNING_CERTIFICATES)
                info.signingInfo?.apkContentsSigners?.firstOrNull()?.toByteArray()
            } else {
                @Suppress("DEPRECATION")
                val info = pm.getPackageInfo(context.packageName, PackageManager.GET_SIGNATURES)
                @Suppress("DEPRECATION")
                info.signatures?.firstOrNull()?.toByteArray()
            } ?: return null
            val digest = MessageDigest.getInstance("SHA-256").digest(certBytes)
            digest.joinToString(":") { String.format("%02X", it) }
        } catch (_: Throwable) {
            null
        }
    }
}
