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
            WearDataLayerClient.PATH_ACK_MESSAGE -> {
                handleCommandAckPayload(raw)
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
            }
        }
    }

    override fun onCapabilityChanged(capabilityInfo: CapabilityInfo) {
        if (capabilityInfo.name == WearDataLayerClient.CAPABILITY_WATCH_SENSOR_NODE) {
            val connected = capabilityInfo.nodes.isNotEmpty()
            Log.i(TAG, "Watch sensor capability changed: connected=$connected (nodes=${capabilityInfo.nodes.size})")
            WearDataLayerBridge.notifyWatchConnectionChanged(connected)
        }
    }

    override fun onDestroy() {
        serviceScope.cancel()
        super.onDestroy()
    }

    private fun handleTelemetryBatchPayload(rawJson: String, sourceNodeId: String?) {
        val receivedAtMs = System.currentTimeMillis()
        val obj = try {
            JSONObject(rawJson)
        } catch (t: Throwable) {
            Log.w(TAG, "Ignoring malformed watch telemetry batch: ${t.message}")
            return
        }
        val batchId = obj.optString("batch_id", "").trim()
        val patientHash = obj.optString("patient_hash", "").trim()
        val watchModel = obj.optString("watch_model", "").trim()
        val sdkVersion = obj.optString("sdk_version", "1.4.01.00").trim()
        val sentAtMs = obj.optLong("sent_at_utc_ms", receivedAtMs)
        val recArr = obj.optJSONArray("records") ?: return
        val records = mutableListOf<JSONObject>()
        for (i in 0 until recArr.length()) {
            recArr.optJSONObject(i)?.let(records::add)
        }
        if (records.isEmpty()) return

        val addedCount = WearRelayStorage.appendIncomingBatch(
            context = applicationContext,
            batchPatientHash = patientHash,
            watchModel = watchModel,
            sdkVersion = sdkVersion,
            sentAtUtcMs = sentAtMs,
            receivedAtUtcMs = receivedAtMs,
            records = records,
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
            Log.i(TAG, "Stored $addedCount watch telemetry records from batch $batchId (watch=$watchModel)")
            // Schedule background upload to Backend (works even when screen is off & Flutter closed!)
            WearBackgroundUploadWorker.enqueue(applicationContext)
            // Also notify attached Flutter bridge immediately if app is alive
            WearDataLayerBridge.notifyTelemetryAvailable(addedCount)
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
        Log.i(
            TAG,
            "Watch ACK [${obj.optString("command_type")}] status=${obj.optString("status")} " +
                "hr=${obj.optBoolean("hr_active")} spo2=${obj.optBoolean("spo2_active")} " +
                "screen=${obj.optBoolean("screen_interactive")} detail=${obj.optString("detail")}"
        )
        WearDataLayerBridge.notifyCommandAck(rawJson)
    }

    companion object {
        private const val TAG = "AegisPhoneWearListener"
    }
}
