package com.hai.aegis.wear.service

import android.util.Log
import com.google.android.gms.wearable.CapabilityInfo
import com.google.android.gms.wearable.DataEvent
import com.google.android.gms.wearable.DataEventBuffer
import com.google.android.gms.wearable.DataMapItem
import com.google.android.gms.wearable.MessageEvent
import com.google.android.gms.wearable.WearableListenerService
import com.hai.aegis.wear.transport.WearTransportPaths
import java.nio.charset.StandardCharsets

/**
 * Wear OS Data Layer listener running on Galaxy Watch8 Classic.
 * Receives commands and telemetry delivery ACKs from the paired phone even when the watch
 * screen is off, and triggers reconnect queue flushes when the phone becomes reachable again.
 */
class AegisWearCommandListenerService : WearableListenerService() {

    override fun onMessageReceived(messageEvent: MessageEvent) {
        val path = messageEvent.path
        val payload = String(messageEvent.data, StandardCharsets.UTF_8)
        val runtime = WearSensorRuntime.getInstance(this)
        runtime.markPhoneReachable(true)
        when (path) {
            WearTransportPaths.PATH_COMMAND_MESSAGE -> {
                Log.i(TAG, "Received Data Layer command message from ${messageEvent.sourceNodeId}")
                val isFlushCommand = payload.contains("\"FLUSH_HR\"")
                val isLiveBpmPoll = payload.contains("\"POLL_LIVE_BPM\"")
                val flushLeaseId = if (isFlushCommand) {
                    // HR-02B + TASK C: per-command tokenized lease (<= 15s) so concurrent FLUSH_HR
                    // commands or Alarm/FGS handoff NEVER drop each other's WakeLock.
                    WearFlushWakeLockHandoff.acquireCommandLease(this)
                } else {
                    0L
                }
                val liveBpmLeaseId = if (!isFlushCommand && isLiveBpmPoll) {
                    // HR-03 + TASK C: dedicated tokenized <=5s WakeLock strictly for foreground Workout live BPM poll.
                    WearLiveBpmWakeLock.acquireLease(this)
                } else {
                    0L
                }
                runtime.handleIncomingCommandJson(
                    rawJson = payload,
                    flushWakeLockLeaseId = flushLeaseId,
                    liveBpmWakeLockLeaseId = liveBpmLeaseId,
                )
            }
            WearTransportPaths.PATH_TELEMETRY_ACK -> {
                runtime.handleTelemetryAckJson(payload)
            }
            WearTransportPaths.PATH_WORKOUT_REPLY_ACK -> {
                runtime.handleWorkoutReplyAckJson(payload)
            }
            WearTransportPaths.PATH_WORKOUT_FINISH_ACK -> {
                runtime.handleWorkoutFinishAckJson(payload)
            }
            else -> super.onMessageReceived(messageEvent)
        }
    }

    override fun onDataChanged(dataEvents: DataEventBuffer) {
        val runtime = WearSensorRuntime.getInstance(this)
        val pendingItems = mutableListOf<Pair<String, String>>()
        for (event in dataEvents) {
            if (event.type != DataEvent.TYPE_CHANGED) continue
            val path = event.dataItem.uri.path ?: continue
            if (path == WearTransportPaths.PATH_COMMAND_STATE ||
                path.startsWith("${WearTransportPaths.PATH_COMMAND_STATE}/")
            ) {
                val dataMap = DataMapItem.fromDataItem(event.dataItem).dataMap
                val payload = dataMap.getString(WearTransportPaths.DATA_KEY_PAYLOAD_JSON)
                if (!payload.isNullOrBlank()) {
                    pendingItems.add(path to payload)
                }
            }
        }
        // HR-03A (HIGH-1): Always apply `/binding_reset` BEFORE `/mode` (or other command_state
        // paths) when Watch reconnects after an offline logout + new-patient login so the revoked
        // patient binding clears cleanly before the new patient's monitoring directive is evaluated.
        val bindingResetPath = "${WearTransportPaths.PATH_COMMAND_STATE}/binding_reset"
        val ordered = pendingItems.sortedBy { (path, _) -> if (path == bindingResetPath) 0 else 1 }
        for ((path, payload) in ordered) {
            Log.i(TAG, "Received persistent command_state DataItem ($path)")
            runtime.handleIncomingCommandJson(payload)
        }
    }

    override fun onCapabilityChanged(capabilityInfo: CapabilityInfo) {
        if (capabilityInfo.name == WearTransportPaths.CAPABILITY_PHONE_RELAY_NODE) {
            val runtime = WearSensorRuntime.getInstance(this)
            if (capabilityInfo.nodes.isNotEmpty()) {
                Log.i(TAG, "Phone relay node reachable (${capabilityInfo.nodes.size}); flushing watch queue")
                runtime.markPhoneReachable(true)
                runtime.triggerReconnectFlush()
            } else {
                Log.i(TAG, "Phone relay capability lost; verifying Data Layer reachability")
                runtime.refreshPhoneReachabilityAsync()
            }
        }
    }

    companion object {
        private const val TAG = "AegisWearListener"
    }
}
