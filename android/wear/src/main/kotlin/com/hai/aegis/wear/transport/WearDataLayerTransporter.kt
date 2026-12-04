package com.hai.aegis.wear.transport

import android.content.Context
import android.net.Uri
import android.util.Log
import com.google.android.gms.wearable.CapabilityClient
import com.google.android.gms.wearable.PutDataMapRequest
import com.google.android.gms.wearable.Wearable
import kotlinx.coroutines.tasks.await
import java.nio.charset.StandardCharsets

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
        var delivered = false

        val nodeId = findReachablePhoneNodeId()
        if (nodeId != null) {
            try {
                messageClient.sendMessage(nodeId, WearTransportPaths.PATH_ACK_MESSAGE, bytes).await()
                delivered = true
            } catch (t: Throwable) {
                Log.w(TAG, "ACK MessageClient failed for ${ack.commandId}: ${t.message}")
            }
        }

        // Also mirror latest ACK in a single rolling DataClient URI so reconnects receive terminal state without unbounded DataItem growth.
        try {
            val req = PutDataMapRequest.create("${WearTransportPaths.PATH_ACK_DATA_PREFIX}latest").apply {
                dataMap.putString(WearTransportPaths.DATA_KEY_PAYLOAD_JSON, json)
                dataMap.putLong(WearTransportPaths.DATA_KEY_UPDATED_AT_MS, System.currentTimeMillis())
            }.asPutDataRequest().setUrgent()
            dataClient.putDataItem(req).await()
            delivered = true
        } catch (t: Throwable) {
            Log.w(TAG, "ACK DataClient mirror failed for ${ack.commandId}: ${t.message}")
        }
        return delivered
    }

    suspend fun sendTelemetryBatch(
        batch: PendingTelemetryBatch,
        watchModel: String,
        sdkVersion: String,
    ): Boolean {
        val nowMs = System.currentTimeMillis()
        val json = batch.toWirePayloadJson(
            watchModel = watchModel,
            sdkVersion = sdkVersion,
            sentAtUtcMs = nowMs,
        )
        val bytes = json.toByteArray(StandardCharsets.UTF_8)

        val nodeId = findReachablePhoneNodeId()
        if (nodeId != null) {
            try {
                messageClient.sendMessage(nodeId, WearTransportPaths.PATH_TELEMETRY_BATCH, bytes).await()
                Log.i(TAG, "Sent telemetry batch ${batch.batchId} (${batch.records.size} rec) via MessageClient to $nodeId")
                return true
            } catch (t: Throwable) {
                Log.w(TAG, "MessageClient send failed for batch ${batch.batchId}, falling back to DataClient: ${t.message}")
            }
        }

        // Durable DataClient fallback: Wear OS syncs DataItem automatically on Bluetooth reconnect.
        return try {
            val req = PutDataMapRequest.create("${WearTransportPaths.PATH_TELEMETRY_PENDING_PREFIX}${batch.batchId}").apply {
                dataMap.putString(WearTransportPaths.DATA_KEY_PAYLOAD_JSON, json)
                dataMap.putLong(WearTransportPaths.DATA_KEY_UPDATED_AT_MS, nowMs)
            }.asPutDataRequest().setUrgent()
            dataClient.putDataItem(req).await()
            Log.i(TAG, "Queued telemetry batch ${batch.batchId} (${batch.records.size} rec) via DataClient fallback")
            true
        } catch (t: Throwable) {
            Log.e(TAG, "DataClient fallback failed for batch ${batch.batchId}: ${t.message}")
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
