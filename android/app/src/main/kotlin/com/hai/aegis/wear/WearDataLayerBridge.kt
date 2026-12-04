package com.hai.aegis.wear

import android.content.Context
import android.os.Handler
import android.os.Looper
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
                    val changed = WearRelayStorage.bindPatientRelay(
                        context = appContext,
                        patientId = patientId,
                        apiBaseUrl = apiBaseUrl,
                        accessToken = accessToken,
                        cycleId = cycleId,
                    )
                    if (changed) {
                        WearDataLayerClient.sendCommand(
                            context = appContext,
                            commandType = "RESET_PATIENT_BINDING",
                        )
                    }
                    // If encrypted background records were already waiting before cycle/token became ready, upload now
                    if (WearRelayStorage.getPendingBackgroundUploadRecords(appContext).isNotEmpty()) {
                        WearBackgroundUploadWorker.enqueue(appContext)
                    }
                    mainHandler.post {
                        result.success(
                            mapOf(
                                "bound" to true,
                                "patientChanged" to changed,
                                "patientHash" to WearRelayStorage.getBoundPatientHash(appContext),
                            )
                        )
                    }
                }
            }
            "clearPatientRelay" -> {
                scope.launch {
                    val prevHash = WearRelayStorage.getBoundPatientHash(appContext)
                    WearRelayStorage.clearPatientRelay(appContext)
                    if (!prevHash.isNullOrBlank()) {
                        WearDataLayerClient.sendCommand(
                            context = appContext,
                            commandType = "RESET_PATIENT_BINDING",
                            explicitPatientHash = "",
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
                scope.launch {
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
                                "records" to mapped,
                            )
                        )
                    }
                }
            }
            "acknowledgeReceivedBuffer" -> {
                val patientId = call.argument<String>("patientId")?.trim().orEmpty()
                val snapshotSeq = call.argument<Int>("snapshotSeq") ?: 0
                scope.launch {
                    val ok = WearRelayStorage.acknowledgeRecordsForPatient(appContext, patientId, snapshotSeq)
                    mainHandler.post { result.success(ok) }
                }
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

        fun notifyTelemetryAvailable(addedCount: Int) {
            activeBridge?.pushToFlutter("onWatchTelemetryAvailable", mapOf("addedCount" to addedCount))
        }

        fun notifyCommandAck(rawAckJson: String) {
            activeBridge?.pushToFlutter("onWatchCommandAck", mapOf("ackJson" to rawAckJson))
        }

        fun notifyWatchConnectionChanged(connected: Boolean) {
            activeBridge?.pushToFlutter("onWatchConnectionChanged", mapOf("connected" to connected))
        }
    }
}
