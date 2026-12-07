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
import androidx.health.connect.client.records.metadata.DataOrigin
import androidx.health.connect.client.records.metadata.Device
import androidx.health.connect.client.records.metadata.Metadata
import androidx.health.connect.client.request.AggregateRequest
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
    private var pendingPermissionMode: String = "baseline"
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
            val mode = pendingPermissionMode
            pendingPermissionResult = null
            pendingPermissionMode = "baseline"
            if (callback != null) {
                val hasHr = granted.contains(PERM_READ_HEART_RATE)
                val hasSpo2 = granted.contains(PERM_READ_OXYGEN_SATURATION)
                if (mode == "wellness") {
                    val hasAny = HealthConnectSyncEngine.SUPPORTED_METRICS.any {
                        granted.contains(it.permission)
                    }
                    callback.success(
                        mapOf(
                            "grantedPermissions" to granted.toList().sorted(),
                            "metricPermissions" to HealthConnectSyncEngine.buildPermissionsMap(granted),
                            "hasAnyReadPermission" to hasAny,
                            "hasBackgroundPermission" to granted.contains(HealthConnectSyncEngine.PERM_READ_BACKGROUND),
                            "grantedTypesSignature" to HealthConnectSyncEngine.buildGrantedTypesSignature(granted),
                            "hasHeartRatePermission" to hasHr,
                            "hasSpo2Permission" to hasSpo2,
                            "hasBaselineVitalsPermissions" to (hasHr && hasSpo2),
                        ),
                    )
                } else {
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
            // S2 Baseline Auto-Fill methods
            "getStatus" -> handleGetStatus(result)
            "requestBaselinePermissions" -> handleRequestPermissions(BASELINE_PERMISSIONS, "baseline", result)
            "openHealthConnectSettings" -> handleOpenSettings(result)
            "readBaselineVitals" -> handleReadBaselineVitals(call, result)
            // S3 Background Sync & Wellness Daily methods
            "getWellnessSyncStatus" -> handleGetWellnessSyncStatus(result)
            "requestWellnessPermissions" -> handleRequestPermissions(
                HealthConnectSyncEngine.ALL_WELLNESS_READ_PERMISSIONS,
                "wellness",
                result,
            )
            "pullIncrementalChanges" -> handlePullIncrementalChanges(call, result)
            "scheduleBackgroundSync" -> handleScheduleBackgroundSync(call, result)
            "cancelBackgroundSync" -> handleCancelBackgroundSync(result)
            "drainBackgroundBuffer" -> handleDrainBackgroundBuffer(call, result)
            "acknowledgeBackgroundBuffer" -> handleAcknowledgeBackgroundBuffer(call, result)
            "clearPatientBackgroundState" -> handleClearPatientBackgroundState(result)
            "runBackgroundWorkerNow" -> handleRunBackgroundWorkerNow(call, result)
            // HR-04 Phase 3 Unified Health Metrics (Samsung Health Data SDK primary + HC fallback)
            "bindHealthMetricsSession" -> handleBindHealthMetricsSession(call, result)
            "getHealthMetricsSyncStatus" -> handleGetHealthMetricsSyncStatus(result)
            "requestSamsungDataPermissions" -> handleRequestSamsungDataPermissions(result)
            "runHealthMetricsSyncNow" -> handleRunHealthMetricsSyncNow(call, result)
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

    private fun handleRequestPermissions(
        permissions: Set<String>,
        mode: String,
        result: MethodChannel.Result,
    ) {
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
        pendingPermissionMode = mode
        try {
            launcher.launch(permissions)
        } catch (e: Exception) {
            pendingPermissionResult = null
            pendingPermissionMode = "baseline"
            result.error(
                "HC_PERMISSION_LAUNCH_ERROR",
                e.message ?: "Failed to launch Health Connect permissions UI.",
                null,
            )
        }
    }

    private fun handleGetWellnessSyncStatus(result: MethodChannel.Result) {
        scope.launch {
            try {
                val status = withContext(Dispatchers.IO) {
                    HealthConnectSyncEngine.getWellnessSyncStatus(activity.applicationContext)
                }
                result.success(status)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                result.error(
                    "HC_WELLNESS_STATUS_ERROR",
                    e.message ?: "Failed to query Health Connect wellness sync status.",
                    null,
                )
            }
        }
    }

    private fun handlePullIncrementalChanges(call: MethodCall, result: MethodChannel.Result) {
        val changesToken = call.argument<String>("changesToken")
        val previousSig = call.argument<String>("previousGrantedTypesSignature")
        val lookbackHours = call.argument<Number>("fallbackLookbackHours")?.toInt()
            ?: HealthConnectSyncEngine.DEFAULT_FALLBACK_LOOKBACK_HOURS

        scope.launch {
            try {
                // P1-2: Do NOT advance WorkManager's seeded token here!
                // Token advancement happens strictly via acknowledgeBackgroundBuffer /
                // scheduleBackgroundSync AFTER Flutter enqueues & persists into Vault.
                val payload = withContext(Dispatchers.IO) {
                    HealthConnectSyncEngine.pullIncrementalChanges(
                        context = activity.applicationContext,
                        changesToken = changesToken,
                        previousGrantedTypesSignature = previousSig,
                        fallbackLookbackHours = lookbackHours,
                        requireBackgroundPermission = false,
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
                    "HC_INCREMENTAL_SYNC_ERROR",
                    e.message ?: "Failed to pull Health Connect incremental changes.",
                    null,
                )
            }
        }
    }

    private fun handleScheduleBackgroundSync(call: MethodCall, result: MethodChannel.Result) {
        val patientId = call.argument<String>("patientId")?.trim() ?: ""
        val intervalMinutes = call.argument<Number>("intervalMinutes")?.toLong() ?: 30L
        val seedToken = call.argument<String>("seedChangesToken")
        val seedSig = call.argument<String>("seedGrantedSignature")
        if (patientId.isEmpty()) {
            result.success(false)
            return
        }
        val ok = HealthConnectBackgroundWorker.schedulePeriodicSync(
            context = activity.applicationContext,
            patientId = patientId,
            intervalMinutes = intervalMinutes,
            seedChangesToken = seedToken,
            seedGrantedSignature = seedSig,
        )
        result.success(ok)
    }

    private fun handleCancelBackgroundSync(result: MethodChannel.Result) {
        HealthConnectBackgroundWorker.cancelAndClearPatientState(activity.applicationContext)
        result.success(true)
    }

    private fun handleDrainBackgroundBuffer(call: MethodCall, result: MethodChannel.Result) {
        val patientId = call.argument<String>("patientId")?.trim() ?: ""
        scope.launch {
            try {
                val drained = withContext(Dispatchers.IO) {
                    HealthConnectBackgroundWorker.drainBufferForPatient(
                        context = activity.applicationContext,
                        expectedPatientId = patientId,
                    )
                }
                result.success(drained)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                result.error(
                    "HC_DRAIN_ERROR",
                    e.message ?: "Failed to drain Health Connect background buffer.",
                    null,
                )
            }
        }
    }

    private fun handleAcknowledgeBackgroundBuffer(call: MethodCall, result: MethodChannel.Result) {
        val patientId = call.argument<String>("patientId")?.trim() ?: ""
        val snapshotSeq = call.argument<Number>("snapshotSeq")?.toLong() ?: 0L
        val nextToken = call.argument<String>("nextChangesToken")
        val nextSig = call.argument<String>("nextGrantedSignature")
        val ok = HealthConnectBackgroundWorker.acknowledgeBufferForPatient(
            context = activity.applicationContext,
            expectedPatientId = patientId,
            snapshotSeq = snapshotSeq,
            nextChangesToken = nextToken,
            nextGrantedSignature = nextSig,
        )
        result.success(ok)
    }

    private fun handleClearPatientBackgroundState(result: MethodChannel.Result) {
        HealthConnectBackgroundWorker.cancelAndClearPatientState(activity.applicationContext)
        result.success(true)
    }

    private fun handleRunBackgroundWorkerNow(call: MethodCall, result: MethodChannel.Result) {
        val patientId = call.argument<String>("patientId")?.trim() ?: ""
        val seedToken = call.argument<String>("seedChangesToken")
        val seedSig = call.argument<String>("seedGrantedSignature")
        if (patientId.isEmpty()) {
            result.success(false)
            return
        }
        val ok = HealthConnectBackgroundWorker.enqueueOneShotNow(
            context = activity.applicationContext,
            patientId = patientId,
            seedChangesToken = seedToken,
            seedGrantedSignature = seedSig,
        )
        result.success(ok)
    }

    private fun handleBindHealthMetricsSession(call: MethodCall, result: MethodChannel.Result) {
        val patientId = call.argument<String>("patientId")?.trim() ?: ""
        val cycleId = call.argument<String>("cycleId")?.trim() ?: ""
        val apiBaseUrl = call.argument<String>("apiBaseUrl")?.trim() ?: ""
        val accessToken = call.argument<String>("accessToken")?.trim() ?: ""
        val cycleFloorUtcMs = call.argument<Number>("cycleFloorUtcMs")?.toLong()
        val intervalMinutes = call.argument<Number>("intervalMinutes")?.toLong()
            ?: HealthMetricsSyncConfig.TARGET_PERIODIC_INTERVAL_MINUTES
        val schedulePeriodic = call.argument<Boolean>("schedulePeriodic") ?: true

        val appCtx = activity.applicationContext
        val bound = HealthMetricsCursorStore.bindSession(
            context = appCtx,
            patientId = patientId,
            cycleId = cycleId,
            apiBaseUrl = apiBaseUrl,
            accessToken = accessToken,
            cycleFloorUtcMs = cycleFloorUtcMs,
        )
        if (!bound) {
            result.success(false)
            return
        }
        if (schedulePeriodic) {
            HealthMetricsSyncWorker.schedulePeriodic60m(appCtx, intervalMinutes)
        }
        result.success(true)
    }

    private fun handleGetHealthMetricsSyncStatus(result: MethodChannel.Result) {
        scope.launch {
            try {
                val payload = withContext(Dispatchers.IO) {
                    val appCtx = activity.applicationContext
                    val dataSdkStatus = SamsungHealthDataSyncAdapter.getStatus(appCtx)
                    val opStatus = HealthMetricsCursorStore.readOperationalStatus(appCtx)
                    mapOf(
                        "dataSdk" to dataSdkStatus,
                        "worker" to opStatus,
                        "targetIntervalMinutes" to HealthMetricsSyncConfig.TARGET_PERIODIC_INTERVAL_MINUTES,
                    )
                }
                result.success(payload)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                result.error(
                    "HR04_STATUS_ERROR",
                    e.message ?: "Failed to query unified health metrics status.",
                    null,
                )
            }
        }
    }

    private fun handleRequestSamsungDataPermissions(result: MethodChannel.Result) {
        scope.launch {
            try {
                val res = SamsungHealthDataSyncAdapter.requestReadOnlyPermissions(activity)
                result.success(res)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                result.error(
                    "SHDS_PERMISSION_ERROR",
                    e.message ?: "Failed to request Samsung Health Data SDK read-only permissions.",
                    null,
                )
            }
        }
    }

    private fun handleRunHealthMetricsSyncNow(call: MethodCall, result: MethodChannel.Result) {
        val delaySeconds = call.argument<Number>("delaySeconds")?.toLong() ?: 0L
        val ok = HealthMetricsSyncWorker.enqueueControlledOneShot(
            context = activity.applicationContext,
            delaySeconds = delaySeconds,
        )
        result.success(ok)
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
                    var samsungAverageHrBpm: Double? = null
                    var samsungAverageSource: String? = null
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

                        // HR-01: Additionally query ready Samsung Health average HR via existing
                        // Health Connect integration if available; never blocks or creates extra SDKs.
                        try {
                            val agg = client.aggregate(
                                AggregateRequest(
                                    metrics = setOf(HeartRateRecord.BPM_AVG),
                                    timeRangeFilter = timeFilter,
                                    dataOriginFilter = setOf(DataOrigin(SAMSUNG_HEALTH_PACKAGE)),
                                ),
                            )
                            val avgBpm = agg[HeartRateRecord.BPM_AVG]
                            if (avgBpm != null && avgBpm in 20L..300L) {
                                samsungAverageHrBpm = avgBpm.toDouble()
                                samsungAverageSource = "health_connect_aggregate_bpm_avg:$SAMSUNG_HEALTH_PACKAGE"
                            }
                        } catch (e: kotlinx.coroutines.CancellationException) {
                            throw e
                        } catch (_: Exception) {
                            // Optional Samsung Health aggregate unavailable; non-blocking.
                        }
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
                        "samsungAverageHrBpm" to samsungAverageHrBpm,
                        "samsungAverageSource" to samsungAverageSource,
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
