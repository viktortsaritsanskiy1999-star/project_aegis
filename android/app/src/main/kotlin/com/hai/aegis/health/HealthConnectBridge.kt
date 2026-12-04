package com.hai.aegis.health

import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.activity.result.ActivityResultLauncher
import androidx.health.connect.client.HealthConnectClient
import androidx.health.connect.client.PermissionController
import androidx.health.connect.client.permission.HealthPermission
import androidx.health.connect.client.records.HeartRateRecord
import androidx.health.connect.client.records.OxygenSaturationRecord
import androidx.health.connect.client.records.metadata.Device
import androidx.health.connect.client.records.metadata.Metadata
import androidx.health.connect.client.request.ReadRecordsRequest
import androidx.health.connect.client.time.TimeRangeFilter
import io.flutter.embedding.android.FlutterFragmentActivity
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.time.Instant
import kotlin.math.roundToInt

/**
 * Native Android Health Connect MethodChannel bridge (S2 Contour A).
 *
 * Responsibilities:
 * - Check Health Connect SDK availability and granted baseline vitals permissions.
 * - Launch the official Health Connect PermissionController dialog.
 * - Read real timestamped HeartRateRecord and OxygenSaturationRecord samples over
 *   a caller-specified UTC time window with authentic provenance metadata
 *   (dataOrigin, recordingMethod, device type/manufacturer/model, record metadata.id).
 * - Never fabricates missing vitals or substitutes import time for sensor timestamps.
 */
class HealthConnectBridge(
    private val activity: FlutterFragmentActivity,
) {
    companion object {
        const val CHANNEL_NAME = "com.hai.aegis/health_connect"
        private const val SAMSUNG_HEALTH_PACKAGE = "com.sec.android.app.shealth"

        val PERM_READ_HEART_RATE: String =
            HealthPermission.getReadPermission(HeartRateRecord::class)
        val PERM_READ_OXYGEN_SATURATION: String =
            HealthPermission.getReadPermission(OxygenSaturationRecord::class)

        val BASELINE_PERMISSIONS: Set<String> = setOf(
            PERM_READ_HEART_RATE,
            PERM_READ_OXYGEN_SATURATION,
        )
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private var pendingPermissionResult: MethodChannel.Result? = null
    private var permissionLauncher: ActivityResultLauncher<Set<String>>? = null
    private var attachedChannel: MethodChannel? = null

    /**
     * Must be called during Activity.onCreate() before super.onCreate() / STARTED lifecycle state.
     */
    fun registerActivityResultLauncher() {
        if (permissionLauncher != null) return
        val contract = PermissionController.createRequestPermissionResultContract()
        permissionLauncher = activity.registerForActivityResult(contract) { granted ->
            val callback = pendingPermissionResult
            pendingPermissionResult = null
            if (callback != null) {
                val hasHr = granted.contains(PERM_READ_HEART_RATE)
                val hasSpo2 = granted.contains(PERM_READ_OXYGEN_SATURATION)
                callback.success(
                    mapOf(
                        "grantedPermissions" to granted.toList().sorted(),
                        "hasHeartRatePermission" to hasHr,
                        "hasSpo2Permission" to hasSpo2,
                        "hasBaselineVitalsPermissions" to (hasHr && hasSpo2),
                    ),
                )
            }
        }
    }

    fun attachChannel(channel: MethodChannel) {
        attachedChannel?.setMethodCallHandler(null)
        attachedChannel = channel
        channel.setMethodCallHandler { call, result ->
            handleMethodCall(call, result)
        }
    }

    fun dispose() {
        attachedChannel?.setMethodCallHandler(null)
        attachedChannel = null
        pendingPermissionResult?.error(
            "ACTIVITY_DESTROYED",
            "Activity destroyed while Health Connect permission request was pending.",
            null,
        )
        pendingPermissionResult = null
        scope.cancel()
    }

    private fun handleMethodCall(call: MethodCall, result: MethodChannel.Result) {
        when (call.method) {
            "getStatus" -> handleGetStatus(result)
            "requestBaselinePermissions" -> handleRequestBaselinePermissions(result)
            "openHealthConnectSettings" -> handleOpenSettings(result)
            "readBaselineVitals" -> handleReadBaselineVitals(call, result)
            else -> result.notImplemented()
        }
    }

    private fun getSdkStatusString(): String {
        return when (HealthConnectClient.getSdkStatus(activity.applicationContext)) {
            HealthConnectClient.SDK_AVAILABLE -> "available"
            HealthConnectClient.SDK_UNAVAILABLE_PROVIDER_UPDATE_REQUIRED -> "provider_update_required"
            else -> "unavailable"
        }
    }

    private fun isSamsungHealthInstalled(): Boolean {
        return try {
            val pm = activity.applicationContext.packageManager
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                pm.getPackageInfo(
                    SAMSUNG_HEALTH_PACKAGE,
                    PackageManager.PackageInfoFlags.of(0),
                )
            } else {
                @Suppress("DEPRECATION")
                pm.getPackageInfo(SAMSUNG_HEALTH_PACKAGE, 0)
            }
            true
        } catch (_: Exception) {
            false
        }
    }

    private fun handleGetStatus(result: MethodChannel.Result) {
        val sdkStatus = getSdkStatusString()
        val samsungInstalled = isSamsungHealthInstalled()
        if (sdkStatus != "available") {
            result.success(
                mapOf(
                    "sdkStatus" to sdkStatus,
                    "grantedPermissions" to emptyList<String>(),
                    "hasHeartRatePermission" to false,
                    "hasSpo2Permission" to false,
                    "hasBaselineVitalsPermissions" to false,
                    "samsungHealthInstalled" to samsungInstalled,
                ),
            )
            return
        }

        scope.launch {
            try {
                val granted = withContext(Dispatchers.IO) {
                    val client = HealthConnectClient.getOrCreate(activity.applicationContext)
                    client.permissionController.getGrantedPermissions()
                }
                val hasHr = granted.contains(PERM_READ_HEART_RATE)
                val hasSpo2 = granted.contains(PERM_READ_OXYGEN_SATURATION)
                result.success(
                    mapOf(
                        "sdkStatus" to sdkStatus,
                        "grantedPermissions" to granted.toList().sorted(),
                        "hasHeartRatePermission" to hasHr,
                        "hasSpo2Permission" to hasSpo2,
                        "hasBaselineVitalsPermissions" to (hasHr && hasSpo2),
                        "samsungHealthInstalled" to samsungInstalled,
                    ),
                )
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                result.error(
                    "HC_STATUS_ERROR",
                    e.message ?: "Failed to query Health Connect status.",
                    null,
                )
            }
        }
    }

    private fun handleRequestBaselinePermissions(result: MethodChannel.Result) {
        val sdkStatus = getSdkStatusString()
        if (sdkStatus != "available") {
            result.error(
                "HC_UNAVAILABLE",
                "Health Connect is not available (status=$sdkStatus).",
                null,
            )
            return
        }
        val launcher = permissionLauncher
        if (launcher == null) {
            result.error(
                "HC_LAUNCHER_UNINITIALIZED",
                "Health Connect permission launcher is not initialized.",
                null,
            )
            return
        }
        if (pendingPermissionResult != null) {
            result.error(
                "HC_PERMISSION_IN_FLIGHT",
                "Another Health Connect permission request is already in progress.",
                null,
            )
            return
        }

        pendingPermissionResult = result
        try {
            launcher.launch(BASELINE_PERMISSIONS)
        } catch (e: Exception) {
            pendingPermissionResult = null
            result.error(
                "HC_PERMISSION_LAUNCH_ERROR",
                e.message ?: "Failed to launch Health Connect permissions UI.",
                null,
            )
        }
    }

    private fun handleOpenSettings(result: MethodChannel.Result) {
        try {
            val intent = Intent(HealthConnectClient.ACTION_HEALTH_CONNECT_SETTINGS)
            activity.startActivity(intent)
            result.success(true)
        } catch (_: Exception) {
            result.success(false)
        }
    }

    private fun handleReadBaselineVitals(call: MethodCall, result: MethodChannel.Result) {
        val sdkStatus = getSdkStatusString()
        if (sdkStatus != "available") {
            result.success(
                mapOf(
                    "sdkStatus" to sdkStatus,
                    "hasHeartRatePermission" to false,
                    "hasSpo2Permission" to false,
                    "pulseSamples" to emptyList<Map<String, Any?>>(),
                    "spo2Samples" to emptyList<Map<String, Any?>>(),
                ),
            )
            return
        }

        val startEpochMs = call.argument<Number>("startEpochMs")?.toLong()
        val endEpochMs = call.argument<Number>("endEpochMs")?.toLong()
        if (startEpochMs == null || endEpochMs == null || endEpochMs <= startEpochMs) {
            result.error(
                "HC_INVALID_WINDOW",
                "Valid startEpochMs and endEpochMs (endEpochMs > startEpochMs) are required.",
                null,
            )
            return
        }

        val startInstant = Instant.ofEpochMilli(startEpochMs)
        val endInstant = Instant.ofEpochMilli(endEpochMs)

        scope.launch {
            try {
                val payload = withContext(Dispatchers.IO) {
                    val client = HealthConnectClient.getOrCreate(activity.applicationContext)
                    val granted = client.permissionController.getGrantedPermissions()
                    val hasHr = granted.contains(PERM_READ_HEART_RATE)
                    val hasSpo2 = granted.contains(PERM_READ_OXYGEN_SATURATION)

                    val timeFilter = TimeRangeFilter.between(startInstant, endInstant)

                    val pulseSamples = mutableListOf<Map<String, Any?>>()
                    if (hasHr) {
                        var hrPageToken: String? = null
                        do {
                            val hrResponse = client.readRecords(
                                ReadRecordsRequest(
                                    recordType = HeartRateRecord::class,
                                    timeRangeFilter = timeFilter,
                                    pageToken = hrPageToken,
                                ),
                            )
                            for (record in hrResponse.records) {
                                val meta = extractMetadata(record.metadata)
                                val recordId = record.metadata.id
                                for (sample in record.samples) {
                                    val sampleTimeMs = sample.time.toEpochMilli()
                                    // Strictly filter individual samples inside the requested window
                                    if (sampleTimeMs < startEpochMs || sampleTimeMs > endEpochMs) {
                                        continue
                                    }
                                    pulseSamples.add(
                                        mapOf(
                                            "sampleId" to "hc:hr:$recordId:$sampleTimeMs",
                                            "value" to sample.beatsPerMinute.toInt(),
                                            "timestampEpochMs" to sampleTimeMs,
                                            "dataOrigin" to meta.dataOrigin,
                                            "recordingMethod" to meta.recordingMethod,
                                            "deviceType" to meta.deviceType,
                                            "deviceManufacturer" to meta.deviceManufacturer,
                                            "deviceModel" to meta.deviceModel,
                                        ),
                                    )
                                }
                            }
                            hrPageToken = hrResponse.pageToken
                        } while (hrPageToken != null)
                    }

                    val spo2Samples = mutableListOf<Map<String, Any?>>()
                    if (hasSpo2) {
                        var spo2PageToken: String? = null
                        do {
                            val spo2Response = client.readRecords(
                                ReadRecordsRequest(
                                    recordType = OxygenSaturationRecord::class,
                                    timeRangeFilter = timeFilter,
                                    pageToken = spo2PageToken,
                                ),
                            )
                            for (record in spo2Response.records) {
                                val sampleTimeMs = record.time.toEpochMilli()
                                if (sampleTimeMs < startEpochMs || sampleTimeMs > endEpochMs) {
                                    continue
                                }
                                val meta = extractMetadata(record.metadata)
                                val recordId = record.metadata.id
                                spo2Samples.add(
                                    mapOf(
                                        "sampleId" to "hc:spo2:$recordId:$sampleTimeMs",
                                        "value" to record.percentage.value.roundToInt(),
                                        "timestampEpochMs" to sampleTimeMs,
                                        "dataOrigin" to meta.dataOrigin,
                                        "recordingMethod" to meta.recordingMethod,
                                        "deviceType" to meta.deviceType,
                                        "deviceManufacturer" to meta.deviceManufacturer,
                                        "deviceModel" to meta.deviceModel,
                                    ),
                                )
                            }
                            spo2PageToken = spo2Response.pageToken
                        } while (spo2PageToken != null)
                    }

                    mapOf(
                        "sdkStatus" to sdkStatus,
                        "hasHeartRatePermission" to hasHr,
                        "hasSpo2Permission" to hasSpo2,
                        "pulseSamples" to pulseSamples,
                        "spo2Samples" to spo2Samples,
                    )
                }
                result.success(payload)
            } catch (e: CancellationException) {
                throw e
            } catch (e: SecurityException) {
                result.error(
                    "HC_PERMISSION_DENIED",
                    e.message ?: "Health Connect read permission denied.",
                    null,
                )
            } catch (e: Exception) {
                result.error(
                    "HC_READ_ERROR",
                    e.message ?: "Failed to read baseline vitals from Health Connect.",
                    null,
                )
            }
        }
    }

    private data class RecordProvenance(
        val dataOrigin: String,
        val recordingMethod: String,
        val deviceType: String,
        val deviceManufacturer: String?,
        val deviceModel: String?,
    )

    private fun extractMetadata(metadata: Metadata): RecordProvenance {
        val recordingMethod = when (metadata.recordingMethod) {
            Metadata.RECORDING_METHOD_ACTIVELY_RECORDED -> "active_recorded"
            Metadata.RECORDING_METHOD_AUTOMATICALLY_RECORDED -> "automatically_recorded"
            Metadata.RECORDING_METHOD_MANUAL_ENTRY -> "manual_entry"
            else -> "unknown"
        }
        val device = metadata.device
        val deviceType = when (device?.type) {
            Device.TYPE_WATCH -> "watch"
            Device.TYPE_FITNESS_BAND -> "fitness_band"
            Device.TYPE_PHONE -> "phone"
            Device.TYPE_CHEST_STRAP -> "chest_strap"
            Device.TYPE_RING -> "ring"
            Device.TYPE_HEAD_MOUNTED -> "head_mounted"
            Device.TYPE_SCALE -> "scale"
            Device.TYPE_SMART_DISPLAY -> "smart_display"
            else -> "unknown"
        }
        return RecordProvenance(
            dataOrigin = metadata.dataOrigin.packageName,
            recordingMethod = recordingMethod,
            deviceType = deviceType,
            deviceManufacturer = device?.manufacturer,
            deviceModel = device?.model,
        )
    }
}
