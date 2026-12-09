package com.hai.aegis.wear.transport

import android.content.Context
import android.net.Uri
import android.util.Log
import com.google.android.gms.wearable.CapabilityClient
import com.google.android.gms.wearable.PutDataMapRequest
import com.google.android.gms.wearable.Wearable
import kotlinx.coroutines.tasks.await
import java.nio.charset.StandardCharsets

data class WorkoutReplySendResult(
    val sentViaMessage: Boolean,
    val queuedViaDataClient: Boolean,
) {
    val acceptedByTransport: Boolean get() = sentViaMessage || queuedViaDataClient
}

data class TelemetryBatchSendResult(
    val sent: Boolean,
    val usedDataClient: Boolean,
)

/**
 * Watch -> Phone Wear OS Data Layer transporter (`MessageClient` primary + `DataClient` durable fallback).
 */
class WearDataLayerTransporter(context: Context) {
    private val appContext = context.applicationContext
    private val messageClient by lazy { Wearable.getMessageClient(appContext) }
    private val dataClient by lazy { Wearable.getDataClient(appContext) }
    private val nodeClient by lazy { Wearable.getNodeClient(appContext) }
    private val capabilityClient by lazy { Wearable.getCapabilityClient(appContext) }

    suspend fun findReachablePhoneNodeId(): String? {
        return try {
            val capInfo = capabilityClient
                .getCapability(
                    WearTransportPaths.CAPABILITY_PHONE_RELAY_NODE,
                    CapabilityClient.FILTER_REACHABLE,
                )
                .await()
            val capable = capInfo.nodes.firstOrNull { it.isNearby } ?: capInfo.nodes.firstOrNull()
            if (capable != null) {
                return capable.id
            }
            val connected = nodeClient.connectedNodes.await()
            (connected.firstOrNull { it.isNearby } ?: connected.firstOrNull())?.id
        } catch (t: Throwable) {
            Log.w(TAG, "Unable to resolve reachable phone node: ${t.message}")
            null
        }
    }

    suspend fun sendCommandAck(ack: WearCommandAck): Boolean {
        val json = ack.toJson().toString()
        val bytes = json.toByteArray(StandardCharsets.UTF_8)

        val nodeId = findReachablePhoneNodeId()
        if (nodeId != null) {
            try {
                messageClient.sendMessage(nodeId, WearTransportPaths.PATH_ACK_MESSAGE, bytes).await()
                return true
            } catch (t: Throwable) {
                Log.w(TAG, "ACK MessageClient failed for ${ack.commandId}, falling back to DataClient: ${t.message}")
            }
        }

        // Step 4: Mirror ACK in DataClient ONLY when MessageClient fails or phone is unreachable
        // (eliminates 2x duplicate ACK writes while preserving reconnect visibility).
        return try {
            val req = PutDataMapRequest.create("${WearTransportPaths.PATH_ACK_DATA_PREFIX}latest").apply {
                dataMap.putString(WearTransportPaths.DATA_KEY_PAYLOAD_JSON, json)
                dataMap.putLong(WearTransportPaths.DATA_KEY_UPDATED_AT_MS, System.currentTimeMillis())
            }.asPutDataRequest().setUrgent()
            dataClient.putDataItem(req).await()
            true
        } catch (t: Throwable) {
            Log.w(TAG, "ACK DataClient mirror failed for ${ack.commandId}: ${t.message}")
            false
        }
    }

    /**
     * Step 4: Sends a telemetry batch using MessageClient first without redundant DataClient writes,
     * while preserving durable local queue (`WearTelemetryQueueStore`) until end-to-end Phone ACK.
     * Because `MessageClient.sendMessage()` alone is NOT proof of receipt/persistence, any retry
     * (`batch.attempts > 1`, i.e. prior send went un-ACKed) or failed/unreachable MessageClient
     * escalates to the durable DataClient fallback.
     */
    suspend fun sendTelemetryBatch(
        batch: PendingTelemetryBatch,
        watchModel: String,
        sdkVersion: String,
    ): TelemetryBatchSendResult {
        val nowMs = System.currentTimeMillis()
        val json = batch.toWirePayloadJson(
            watchModel = watchModel,
            sdkVersion = sdkVersion,
            sentAtUtcMs = nowMs,
        )
        val bytes = json.toByteArray(StandardCharsets.UTF_8)

        val nodeId = findReachablePhoneNodeId()
        var messageSent = false
        if (nodeId != null) {
            try {
                messageClient.sendMessage(nodeId, WearTransportPaths.PATH_TELEMETRY_BATCH, bytes).await()
                messageSent = true
                Log.i(TAG, "Sent telemetry batch ${batch.batchId} (${batch.records.size} rec, attempt=${batch.attemptCount}) via MessageClient to $nodeId")
                if (batch.attemptCount <= 1) {
                    return TelemetryBatchSendResult(sent = true, usedDataClient = false)
                }
            } catch (t: Throwable) {
                Log.w(TAG, "MessageClient send failed for batch ${batch.batchId}, falling back to DataClient: ${t.message}")
            }
        }

        // Durable DataClient fallback: used whenever MessageClient failed, phone unreachable,
        // or a previous attempt was not confirmed by end-to-end Phone ACK (attemptCount > 1).
        return try {
            val req = PutDataMapRequest.create("${WearTransportPaths.PATH_TELEMETRY_PENDING_PREFIX}${batch.batchId}").apply {
                dataMap.putString(WearTransportPaths.DATA_KEY_PAYLOAD_JSON, json)
                dataMap.putLong(WearTransportPaths.DATA_KEY_UPDATED_AT_MS, nowMs)
            }.asPutDataRequest().setUrgent()
            dataClient.putDataItem(req).await()
            Log.i(TAG, "Queued telemetry batch ${batch.batchId} (${batch.records.size} rec, attempt=${batch.attemptCount}) via DataClient fallback")
            TelemetryBatchSendResult(sent = true, usedDataClient = true)
        } catch (t: Throwable) {
            Log.e(TAG, "DataClient fallback failed for batch ${batch.batchId}: ${t.message}")
            TelemetryBatchSendResult(sent = messageSent, usedDataClient = false)
        }
    }

    suspend fun sendWorkoutConfirmationReply(reply: WearWorkoutConfirmationReply): WorkoutReplySendResult {
        val json = reply.toJson().toString()
        val bytes = json.toByteArray(StandardCharsets.UTF_8)
        var sentViaMessage = false
        var queuedViaDataClient = false

        val nodeId = findReachablePhoneNodeId()
        if (nodeId != null) {
            try {
                messageClient.sendMessage(nodeId, WearTransportPaths.PATH_WORKOUT_REPLY_MESSAGE, bytes).await()
                sentViaMessage = true
                Log.i(TAG, "Sent workout confirmation reply (${reply.requestId}, isWorkout=${reply.isWorkout}) via MessageClient")
            } catch (t: Throwable) {
                Log.w(TAG, "Workout reply MessageClient failed for ${reply.requestId}: ${t.message}")
            }
        }

        // Durable DataClient fallback so reply survives transient Bluetooth interruption.
        try {
            val req = PutDataMapRequest.create(WearTransportPaths.PATH_WORKOUT_REPLY_DATA).apply {
                dataMap.putString(WearTransportPaths.DATA_KEY_PAYLOAD_JSON, json)
                dataMap.putLong(WearTransportPaths.DATA_KEY_UPDATED_AT_MS, System.currentTimeMillis())
            }.asPutDataRequest().setUrgent()
            dataClient.putDataItem(req).await()
            queuedViaDataClient = true
        } catch (t: Throwable) {
            Log.w(TAG, "Workout reply DataClient fallback failed for ${reply.requestId}: ${t.message}")
        }
        return WorkoutReplySendResult(
            sentViaMessage = sentViaMessage,
            queuedViaDataClient = queuedViaDataClient,
        )
    }

    /**
     * WEAR-UI-01 TASK B: Sends a Watch-initiated workout finish request to Phone over MessageClient,
     * with durable DataClient fallback only when MessageClient fails or Phone is offline.
     */
    suspend fun sendWorkoutFinishRequest(request: WearWorkoutFinishRequest): WorkoutReplySendResult {
        val json = request.toJson().toString()
        val bytes = json.toByteArray(StandardCharsets.UTF_8)
        var sentViaMessage = false
        var queuedViaDataClient = false

        val nodeId = findReachablePhoneNodeId()
        if (nodeId != null) {
            try {
                messageClient.sendMessage(nodeId, WearTransportPaths.PATH_WORKOUT_FINISH_MESSAGE, bytes).await()
                sentViaMessage = true
                Log.i(TAG, "Sent workout finish request (session=${request.sessionId}) via MessageClient")
            } catch (t: Throwable) {
                Log.w(TAG, "Workout finish MessageClient failed for ${request.sessionId}: ${t.message}")
            }
        }

        if (!sentViaMessage) {
            try {
                val req = PutDataMapRequest.create(WearTransportPaths.PATH_WORKOUT_FINISH_DATA).apply {
                    dataMap.putString(WearTransportPaths.DATA_KEY_PAYLOAD_JSON, json)
                    dataMap.putLong(WearTransportPaths.DATA_KEY_UPDATED_AT_MS, System.currentTimeMillis())
                }.asPutDataRequest().setUrgent()
                dataClient.putDataItem(req).await()
                queuedViaDataClient = true
                Log.i(TAG, "Queued offline workout finish request (session=${request.sessionId}) via DataClient")
            } catch (t: Throwable) {
                Log.w(TAG, "Workout finish DataClient fallback failed for ${request.sessionId}: ${t.message}")
            }
        }
        return WorkoutReplySendResult(
            sentViaMessage = sentViaMessage,
            queuedViaDataClient = queuedViaDataClient,
        )
    }

    suspend fun deleteWorkoutFinishDataItem() {
        try {
            val uri = Uri.Builder()
                .scheme("wear")
                .path(WearTransportPaths.PATH_WORKOUT_FINISH_DATA)
                .build()
            dataClient.deleteDataItems(uri).await()
        } catch (t: Throwable) {
            Log.w(TAG, "Failed to prune workout finish DataItem: ${t.message}")
        }
    }

    /**
     * HR-03: Ephemeral UI-only live BPM push Watch -> Phone over `MessageClient`.
     * NEVER writes to `DataClient`, NEVER touches persistent queues, and NEVER uploads to Backend.
     */
    suspend fun sendLiveBpm(payload: WearLiveBpmPayload): Boolean {
        val nodeId = findReachablePhoneNodeId() ?: return false
        return try {
            val bytes = payload.toJson().toString().toByteArray(StandardCharsets.UTF_8)
            messageClient.sendMessage(nodeId, WearTransportPaths.PATH_LIVE_BPM, bytes).await()
            true
        } catch (t: Throwable) {
            Log.w(TAG, "Ephemeral live BPM MessageClient send failed: ${t.message}")
            false
        }
    }

    suspend fun deletePendingBatchDataItem(batchId: String) {
        try {
            val uri = Uri.Builder()
                .scheme("wear")
                .path("${WearTransportPaths.PATH_TELEMETRY_PENDING_PREFIX}$batchId")
                .build()
            dataClient.deleteDataItems(uri).await()
        } catch (t: Throwable) {
            Log.w(TAG, "Failed to prune DataItem for acked batch $batchId: ${t.message}")
        }
    }

    companion object {
        private const val TAG = "AegisWearTransport"
    }
}
