package com.hai.aegis.health

import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import androidx.health.connect.client.HealthConnectClient
import androidx.health.connect.client.changes.DeletionChange
import androidx.health.connect.client.changes.UpsertionChange
import androidx.health.connect.client.permission.HealthPermission
import androidx.health.connect.client.records.ActiveCaloriesBurnedRecord
import androidx.health.connect.client.records.BasalMetabolicRateRecord
import androidx.health.connect.client.records.BloodGlucoseRecord
import androidx.health.connect.client.records.BloodPressureRecord
import androidx.health.connect.client.records.BodyFatRecord
import androidx.health.connect.client.records.BodyTemperatureRecord
import androidx.health.connect.client.records.BodyWaterMassRecord
import androidx.health.connect.client.records.DistanceRecord
import androidx.health.connect.client.records.ExerciseSessionRecord
import androidx.health.connect.client.records.FloorsClimbedRecord
import androidx.health.connect.client.records.HeartRateRecord
import androidx.health.connect.client.records.HeartRateVariabilityRmssdRecord
import androidx.health.connect.client.records.HeightRecord
import androidx.health.connect.client.records.HydrationRecord
import androidx.health.connect.client.records.LeanBodyMassRecord
import androidx.health.connect.client.records.NutritionRecord
import androidx.health.connect.client.records.OxygenSaturationRecord
import androidx.health.connect.client.records.Record
import androidx.health.connect.client.records.RespiratoryRateRecord
import androidx.health.connect.client.records.RestingHeartRateRecord
import androidx.health.connect.client.records.SkinTemperatureRecord
import androidx.health.connect.client.records.SleepSessionRecord
import androidx.health.connect.client.records.StepsRecord
import androidx.health.connect.client.records.TotalCaloriesBurnedRecord
import androidx.health.connect.client.records.WeightRecord
import androidx.health.connect.client.records.metadata.Device
import androidx.health.connect.client.records.metadata.Metadata
import androidx.health.connect.client.request.ChangesTokenRequest
import androidx.health.connect.client.request.ReadRecordsRequest
import androidx.health.connect.client.time.TimeRangeFilter
import java.time.Duration
import java.time.Instant
import java.util.TimeZone
import kotlin.math.round
import kotlin.math.roundToInt
import kotlin.reflect.KClass

/**
 * Shared native Android Health Connect S3 Incremental Sync Engine.
 *
 * Used by both foreground [HealthConnectBridge] and background [HealthConnectBackgroundWorker].
 *
 * Guarantees:
 * - Dynamic permission awareness: never requests ChangesToken for ungranted record types.
 * - Full incremental sync via Health Connect ChangesToken (`UpsertionChange` + `DeletionChange`).
 * - Automatic recovery when `changesTokenExpired == true` or granted permission set expands:
 *   performs bounded fallback window read + issues a fresh ChangesToken.
 * - Preserves exact UTC sensor timestamps and `lastModifiedTimeEpochMs` for collision-free
 *   idempotency & UpsertionChange superseding.
 * - Honest `hardwareOriginVerified` provenance flag: `true` ONLY when Health Connect metadata
 *   confirms a wearable device type or non-empty device model; `false` when `unknown`.
 * - Never fabricates missing metrics.
 */
object HealthConnectSyncEngine {

    private const val SAMSUNG_HEALTH_PACKAGE = "com.sec.android.app.shealth"
    const val DEFAULT_FALLBACK_LOOKBACK_HOURS = 48
    const val MAX_FALLBACK_LOOKBACK_HOURS = 168 // 7 days max bounded backfill
    const val MAX_SERIALIZED_RECORDS_PER_INCREMENTAL_PULL = 800
    const val MAX_RECORDS_PER_NON_HR_METRIC = 300
    const val MAX_HR_SAMPLES_PER_FALLBACK = 600

    val PERM_READ_HEART_RATE: String =
        HealthPermission.getReadPermission(HeartRateRecord::class)
    val PERM_READ_RESTING_HEART_RATE: String =
        HealthPermission.getReadPermission(RestingHeartRateRecord::class)
    val PERM_READ_OXYGEN_SATURATION: String =
        HealthPermission.getReadPermission(OxygenSaturationRecord::class)
    val PERM_READ_BLOOD_PRESSURE: String =
        HealthPermission.getReadPermission(BloodPressureRecord::class)
    val PERM_READ_SLEEP: String =
        HealthPermission.getReadPermission(SleepSessionRecord::class)
    val PERM_READ_STEPS: String =
        HealthPermission.getReadPermission(StepsRecord::class)
    val PERM_READ_EXERCISE: String =
        HealthPermission.getReadPermission(ExerciseSessionRecord::class)
    val PERM_READ_ACTIVE_CALORIES: String =
        HealthPermission.getReadPermission(ActiveCaloriesBurnedRecord::class)
    val PERM_READ_TOTAL_CALORIES: String =
        HealthPermission.getReadPermission(TotalCaloriesBurnedRecord::class)
    val PERM_READ_RESPIRATORY_RATE: String =
        HealthPermission.getReadPermission(RespiratoryRateRecord::class)
    val PERM_READ_SKIN_TEMPERATURE: String =
        HealthPermission.getReadPermission(SkinTemperatureRecord::class)
    val PERM_READ_HRV: String =
        HealthPermission.getReadPermission(HeartRateVariabilityRmssdRecord::class)
    val PERM_READ_DISTANCE: String =
        HealthPermission.getReadPermission(DistanceRecord::class)
    val PERM_READ_FLOORS_CLIMBED: String =
        HealthPermission.getReadPermission(FloorsClimbedRecord::class)
    val PERM_READ_WEIGHT: String =
        HealthPermission.getReadPermission(WeightRecord::class)
    val PERM_READ_HEIGHT: String =
        HealthPermission.getReadPermission(HeightRecord::class)
    val PERM_READ_BODY_FAT: String =
        HealthPermission.getReadPermission(BodyFatRecord::class)
    val PERM_READ_LEAN_BODY_MASS: String =
        HealthPermission.getReadPermission(LeanBodyMassRecord::class)
    val PERM_READ_BODY_WATER_MASS: String =
        HealthPermission.getReadPermission(BodyWaterMassRecord::class)
    val PERM_READ_BASAL_METABOLIC_RATE: String =
        HealthPermission.getReadPermission(BasalMetabolicRateRecord::class)
    val PERM_READ_NUTRITION: String =
        HealthPermission.getReadPermission(NutritionRecord::class)
    val PERM_READ_HYDRATION: String =
        HealthPermission.getReadPermission(HydrationRecord::class)
    val PERM_READ_BODY_TEMPERATURE: String =
        HealthPermission.getReadPermission(BodyTemperatureRecord::class)
    val PERM_READ_BLOOD_GLUCOSE: String =
        HealthPermission.getReadPermission(BloodGlucoseRecord::class)
    val PERM_READ_BACKGROUND: String =
        HealthPermission.PERMISSION_READ_HEALTH_DATA_IN_BACKGROUND

    data class MetricDescriptor(
        val key: String,
        val permission: String,
        val recordClass: KClass<out Record>,
    )

    val SUPPORTED_METRICS: List<MetricDescriptor> = listOf(
        MetricDescriptor("heart_rate", PERM_READ_HEART_RATE, HeartRateRecord::class),
        MetricDescriptor("resting_heart_rate", PERM_READ_RESTING_HEART_RATE, RestingHeartRateRecord::class),
        MetricDescriptor("oxygen_saturation", PERM_READ_OXYGEN_SATURATION, OxygenSaturationRecord::class),
        MetricDescriptor("blood_pressure", PERM_READ_BLOOD_PRESSURE, BloodPressureRecord::class),
        MetricDescriptor("sleep", PERM_READ_SLEEP, SleepSessionRecord::class),
        MetricDescriptor("steps", PERM_READ_STEPS, StepsRecord::class),
        MetricDescriptor("exercise", PERM_READ_EXERCISE, ExerciseSessionRecord::class),
        MetricDescriptor("active_calories", PERM_READ_ACTIVE_CALORIES, ActiveCaloriesBurnedRecord::class),
        MetricDescriptor("total_calories", PERM_READ_TOTAL_CALORIES, TotalCaloriesBurnedRecord::class),
        MetricDescriptor("distance", PERM_READ_DISTANCE, DistanceRecord::class),
        MetricDescriptor("floors_climbed", PERM_READ_FLOORS_CLIMBED, FloorsClimbedRecord::class),
        MetricDescriptor("weight", PERM_READ_WEIGHT, WeightRecord::class),
        MetricDescriptor("height", PERM_READ_HEIGHT, HeightRecord::class),
        MetricDescriptor("body_fat", PERM_READ_BODY_FAT, BodyFatRecord::class),
        MetricDescriptor("lean_body_mass", PERM_READ_LEAN_BODY_MASS, LeanBodyMassRecord::class),
        MetricDescriptor("body_water_mass", PERM_READ_BODY_WATER_MASS, BodyWaterMassRecord::class),
        MetricDescriptor("basal_metabolic_rate", PERM_READ_BASAL_METABOLIC_RATE, BasalMetabolicRateRecord::class),
        MetricDescriptor("nutrition", PERM_READ_NUTRITION, NutritionRecord::class),
        MetricDescriptor("hydration", PERM_READ_HYDRATION, HydrationRecord::class),
        MetricDescriptor("respiratory_rate", PERM_READ_RESPIRATORY_RATE, RespiratoryRateRecord::class),
        MetricDescriptor("skin_temperature", PERM_READ_SKIN_TEMPERATURE, SkinTemperatureRecord::class),
        MetricDescriptor("body_temperature", PERM_READ_BODY_TEMPERATURE, BodyTemperatureRecord::class),
        MetricDescriptor("blood_glucose", PERM_READ_BLOOD_GLUCOSE, BloodGlucoseRecord::class),
        MetricDescriptor("hrv_rmssd", PERM_READ_HRV, HeartRateVariabilityRmssdRecord::class),
    )

    val ALL_WELLNESS_READ_PERMISSIONS: Set<String> =
        SUPPORTED_METRICS.map { it.permission }.toSet() + PERM_READ_BACKGROUND

    data class RecordProvenance(
        val dataOrigin: String,
        val recordingMethod: String,
        val deviceType: String,
        val deviceManufacturer: String?,
        val deviceModel: String?,
        val hardwareOriginVerified: Boolean,
        val lastModifiedEpochMs: Long,
    )

    fun getSdkStatusString(context: Context): String {
        return when (HealthConnectClient.getSdkStatus(context.applicationContext)) {
            HealthConnectClient.SDK_AVAILABLE -> "available"
            HealthConnectClient.SDK_UNAVAILABLE_PROVIDER_UPDATE_REQUIRED -> "provider_update_required"
            else -> "unavailable"
        }
    }

    fun isSamsungHealthInstalled(context: Context): Boolean {
        return try {
            val pm = context.applicationContext.packageManager
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                pm.getPackageInfo(SAMSUNG_HEALTH_PACKAGE, PackageManager.PackageInfoFlags.of(0))
            } else {
                @Suppress("DEPRECATION")
                pm.getPackageInfo(SAMSUNG_HEALTH_PACKAGE, 0)
            }
            true
        } catch (_: Exception) {
            false
        }
    }

    fun getDeviceTimezoneId(): String = TimeZone.getDefault().id ?: "UTC"

    fun buildGrantedTypesSignature(grantedPermissions: Set<String>): String {
        return SUPPORTED_METRICS
            .filter { grantedPermissions.contains(it.permission) }
            .map { it.key }
            .sorted()
            .joinToString(",")
    }

    fun buildPermissionsMap(grantedPermissions: Set<String>): Map<String, Boolean> {
        val map = LinkedHashMap<String, Boolean>()
        for (metric in SUPPORTED_METRICS) {
            map[metric.key] = grantedPermissions.contains(metric.permission)
        }
        map["background_read"] = grantedPermissions.contains(PERM_READ_BACKGROUND)
        return map
    }

    suspend fun getWellnessSyncStatus(context: Context): Map<String, Any?> {
        val appCtx = context.applicationContext
        val sdkStatus = getSdkStatusString(appCtx)
        val samsungInstalled = isSamsungHealthInstalled(appCtx)
        val deviceTimezone = getDeviceTimezoneId()
        val workerInfo = HealthConnectBackgroundWorker.readWorkerStatus(appCtx)

        if (sdkStatus != "available") {
            return mapOf(
                "sdkStatus" to sdkStatus,
                "samsungHealthInstalled" to samsungInstalled,
                "deviceTimezone" to deviceTimezone,
                "grantedPermissions" to emptyList<String>(),
                "metricPermissions" to buildPermissionsMap(emptySet()),
                "hasAnyReadPermission" to false,
                "hasBackgroundPermission" to false,
                "grantedTypesSignature" to "",
                "workerStatus" to workerInfo,
            )
        }

        val client = HealthConnectClient.getOrCreate(appCtx)
        val granted = client.permissionController.getGrantedPermissions()
        val metricPermissions = buildPermissionsMap(granted)
        val hasAnyRead = SUPPORTED_METRICS.any { granted.contains(it.permission) }
        val hasBackground = granted.contains(PERM_READ_BACKGROUND)

        return mapOf(
            "sdkStatus" to sdkStatus,
            "samsungHealthInstalled" to samsungInstalled,
            "deviceTimezone" to deviceTimezone,
            "grantedPermissions" to granted.toList().sorted(),
            "metricPermissions" to metricPermissions,
            "hasAnyReadPermission" to hasAnyRead,
            "hasBackgroundPermission" to hasBackground,
            "grantedTypesSignature" to buildGrantedTypesSignature(granted),
            "workerStatus" to workerInfo,
        )
    }

    /**
     * Executes an incremental ChangesToken pull OR bounded fallback window read when:
     * - `changesToken` is null/blank (initial S3 bootstrap),
     * - `grantedTypesSignature` changed (user granted additional metrics), OR
     * - Health Connect signals `changesTokenExpired == true`.
     */
    suspend fun pullIncrementalChanges(
        context: Context,
        changesToken: String?,
        previousGrantedTypesSignature: String? = null,
        fallbackLookbackHours: Int = DEFAULT_FALLBACK_LOOKBACK_HOURS,
        requireBackgroundPermission: Boolean = false,
    ): Map<String, Any?> {
        val appCtx = context.applicationContext
        val sdkStatus = getSdkStatusString(appCtx)
        val deviceTimezone = getDeviceTimezoneId()
        val nowInstant = Instant.now()

        if (sdkStatus != "available") {
            return mapOf(
                "sdkStatus" to sdkStatus,
                "syncMode" to "unavailable",
                "deviceTimezone" to deviceTimezone,
                "pulledAtEpochMs" to nowInstant.toEpochMilli(),
                "nextChangesToken" to null,
                "grantedTypesSignature" to "",
                "tokenExpiredRecovered" to false,
                "records" to emptyList<Map<String, Any?>>(),
                "deletedRecordIds" to emptyList<String>(),
                "upsertedRecordIds" to emptyList<String>(),
                "metricCounts" to emptyMap<String, Int>(),
                "grantedMetricKeys" to emptyList<String>(),
            )
        }

        val client = HealthConnectClient.getOrCreate(appCtx)
        val granted = client.permissionController.getGrantedPermissions()
        val hasBackground = granted.contains(PERM_READ_BACKGROUND)

        if (requireBackgroundPermission && !hasBackground) {
            return mapOf(
                "sdkStatus" to sdkStatus,
                "syncMode" to "background_permission_required",
                "deviceTimezone" to deviceTimezone,
                "pulledAtEpochMs" to nowInstant.toEpochMilli(),
                "nextChangesToken" to changesToken,
                "grantedTypesSignature" to buildGrantedTypesSignature(granted),
                "tokenExpiredRecovered" to false,
                "records" to emptyList<Map<String, Any?>>(),
                "deletedRecordIds" to emptyList<String>(),
                "upsertedRecordIds" to emptyList<String>(),
                "metricCounts" to emptyMap<String, Int>(),
                "grantedMetricKeys" to emptyList<String>(),
            )
        }

        val grantedMetrics = SUPPORTED_METRICS.filter { granted.contains(it.permission) }
        val grantedTypesSig = grantedMetrics.map { it.key }.sorted().joinToString(",")
        val grantedMetricKeys = grantedMetrics.map { it.key }.sorted()

        if (grantedMetrics.isEmpty()) {
            return mapOf(
                "sdkStatus" to sdkStatus,
                "syncMode" to "no_permissions",
                "deviceTimezone" to deviceTimezone,
                "pulledAtEpochMs" to nowInstant.toEpochMilli(),
                "nextChangesToken" to null,
                "grantedTypesSignature" to "",
                "tokenExpiredRecovered" to false,
                "records" to emptyList<Map<String, Any?>>(),
                "deletedRecordIds" to emptyList<String>(),
                "upsertedRecordIds" to emptyList<String>(),
                "metricCounts" to emptyMap<String, Int>(),
                "grantedMetricKeys" to emptyList<String>(),
            )
        }

        val grantedRecordClasses: Set<KClass<out Record>> =
            grantedMetrics.map { it.recordClass }.toSet()

        val clampedLookbackHours = fallbackLookbackHours.coerceIn(1, MAX_FALLBACK_LOOKBACK_HOURS)
        val signatureChanged =
            !previousGrantedTypesSignature.isNullOrBlank() &&
                previousGrantedTypesSignature != grantedTypesSig

        // Case 1: Try incremental ChangesToken pull when we have a valid token & matching signature
        if (!changesToken.isNullOrBlank() && !signatureChanged) {
            val serialized = mutableListOf<Map<String, Any?>>()
            val deletedIds = LinkedHashSet<String>()
            val upsertedIds = LinkedHashSet<String>()
            val metricCounts = LinkedHashMap<String, Int>()
            val exerciseWindows = mutableListOf<ExerciseWindow>()

            var cursor: String = changesToken
            var tokenExpired = false
            var pageGuard = 0

            try {
                do {
                    pageGuard++
                    val response = client.getChanges(cursor)
                    if (response.changesTokenExpired) {
                        tokenExpired = true
                        break
                    }
                    // First pass on page: collect ExerciseSession windows for HR workout tagging
                    for (change in response.changes) {
                        if (change is UpsertionChange && change.record is ExerciseSessionRecord) {
                            val ex = change.record as ExerciseSessionRecord
                            exerciseWindows.add(
                                ExerciseWindow(
                                    recordId = ex.metadata.id,
                                    workoutType = mapExerciseType(ex.exerciseType),
                                    startMs = ex.startTime.toEpochMilli(),
                                    endMs = ex.endTime.toEpochMilli(),
                                ),
                            )
                        }
                    }
                    // Second pass: process ALL changes on this page in order before deciding
                    // whether to stop pagination, so nextChangesToken NEVER skips unprocessed records
                    // on the current page (P1-3) and same-pull Upsert+Delete never resurrects deleted IDs (P1-4).
                    for (change in response.changes) {
                        when (change) {
                            is DeletionChange -> {
                                val delId = change.recordId.trim()
                                if (delId.isNotEmpty()) {
                                    deletedIds.add(delId)
                                    upsertedIds.remove(delId)
                                    serialized.removeAll { it["hcRecordId"]?.toString() == delId }
                                }
                            }
                            is UpsertionChange -> {
                                val rec = change.record
                                val recId = rec.metadata.id.trim()
                                if (recId.isNotEmpty()) {
                                    deletedIds.remove(recId)
                                    upsertedIds.add(recId)
                                    serialized.removeAll { it["hcRecordId"]?.toString() == recId }
                                }
                                val items = serializeRecord(rec, exerciseWindows)
                                serialized.addAll(items)
                            }
                        }
                    }
                    cursor = response.nextChangesToken
                } while (response.hasMore && pageGuard < 25 && serialized.size < MAX_SERIALIZED_RECORDS_PER_INCREMENTAL_PULL)
            } catch (_: Exception) {
                // Treat invalid/corrupted token as expired and fall back cleanly
                tokenExpired = true
            }

            if (!tokenExpired) {
                for (item in serialized) {
                    val mType = item["metricType"]?.toString() ?: "unknown"
                    metricCounts[mType] = (metricCounts[mType] ?: 0) + 1
                }
                return mapOf(
                    "sdkStatus" to sdkStatus,
                    "syncMode" to "incremental",
                    "deviceTimezone" to deviceTimezone,
                    "pulledAtEpochMs" to nowInstant.toEpochMilli(),
                    "nextChangesToken" to cursor,
                    "grantedTypesSignature" to grantedTypesSig,
                    "tokenExpiredRecovered" to false,
                    "records" to serialized,
                    "deletedRecordIds" to deletedIds.toList(),
                    "upsertedRecordIds" to upsertedIds.toList(),
                    "metricCounts" to metricCounts,
                    "grantedMetricKeys" to grantedMetricKeys,
                )
            }

            // Token expired -> recover via bounded fallback window read + fresh token
            return performFallbackWindowSync(
                client = client,
                grantedMetrics = grantedMetrics,
                grantedRecordClasses = grantedRecordClasses,
                grantedTypesSig = grantedTypesSig,
                grantedMetricKeys = grantedMetricKeys,
                nowInstant = nowInstant,
                lookbackHours = clampedLookbackHours,
                tokenExpiredRecovered = true,
                syncMode = "token_expired_fallback",
                sdkStatus = sdkStatus,
                deviceTimezone = deviceTimezone,
            )
        }

        // Case 2: Initial bootstrap OR newly granted permissions expanded -> fallback window + fresh token
        return performFallbackWindowSync(
            client = client,
            grantedMetrics = grantedMetrics,
            grantedRecordClasses = grantedRecordClasses,
            grantedTypesSig = grantedTypesSig,
            grantedMetricKeys = grantedMetricKeys,
            nowInstant = nowInstant,
            lookbackHours = clampedLookbackHours,
            tokenExpiredRecovered = false,
            syncMode = if (signatureChanged) "permissions_expanded_backfill" else "initial_backfill",
            sdkStatus = sdkStatus,
            deviceTimezone = deviceTimezone,
        )
    }

    private suspend fun performFallbackWindowSync(
        client: HealthConnectClient,
        grantedMetrics: List<MetricDescriptor>,
        grantedRecordClasses: Set<KClass<out Record>>,
        grantedTypesSig: String,
        grantedMetricKeys: List<String>,
        nowInstant: Instant,
        lookbackHours: Int,
        tokenExpiredRecovered: Boolean,
        syncMode: String,
        sdkStatus: String,
        deviceTimezone: String,
    ): Map<String, Any?> {
        // Obtain a fresh ChangesToken BEFORE reading records so no writes during the read are missed
        val freshToken = client.getChangesToken(
            ChangesTokenRequest(recordTypes = grantedRecordClasses),
        )

        val startInstant = nowInstant.minus(Duration.ofHours(lookbackHours.toLong()))
        val timeFilter = TimeRangeFilter.between(startInstant, nowInstant)

        val serialized = mutableListOf<Map<String, Any?>>()
        val upsertedIds = LinkedHashSet<String>()
        val metricCounts = LinkedHashMap<String, Int>()
        val exerciseWindows = mutableListOf<ExerciseWindow>()

        // P1-3: Read low-volume, high-signal wellness metrics BEFORE continuous heart_rate,
        // with independent per-metric budgets and `ascendingOrder = false` (newest-first) so
        // high-frequency records can NEVER silently drop recent hours or starve other metrics!
        val priorityOrder = mapOf(
            "exercise" to 0,
            "sleep" to 1,
            "blood_pressure" to 2,
            "oxygen_saturation" to 3,
            "resting_heart_rate" to 4,
            "steps" to 5,
            "active_calories" to 6,
            "total_calories" to 7,
            "distance" to 8,
            "floors_climbed" to 9,
            "weight" to 10,
            "height" to 11,
            "body_fat" to 12,
            "lean_body_mass" to 13,
            "body_water_mass" to 14,
            "basal_metabolic_rate" to 15,
            "nutrition" to 16,
            "hydration" to 17,
            "body_temperature" to 18,
            "blood_glucose" to 19,
            "respiratory_rate" to 20,
            "skin_temperature" to 21,
            "hrv_rmssd" to 22,
            "heart_rate" to 99,
        )
        val orderedMetrics = grantedMetrics.sortedBy { priorityOrder[it.key] ?: 50 }

        for (metric in orderedMetrics) {
            val isHrMetric = metric.key == "heart_rate"
            val perMetricLimit = if (isHrMetric) MAX_HR_SAMPLES_PER_FALLBACK else MAX_RECORDS_PER_NON_HR_METRIC
            val metricBuffer = mutableListOf<Map<String, Any?>>()
            try {
                var pageToken: String? = null
                var pageGuard = 0
                do {
                    pageGuard++
                    val response = client.readRecords(
                        ReadRecordsRequest(
                            recordType = metric.recordClass,
                            timeRangeFilter = timeFilter,
                            ascendingOrder = false,
                            pageToken = pageToken,
                        ),
                    )
                    for (rec in response.records) {
                        val recId = rec.metadata.id.trim()
                        if (recId.isNotEmpty()) {
                            upsertedIds.add(recId)
                        }
                        if (rec is ExerciseSessionRecord) {
                            exerciseWindows.add(
                                ExerciseWindow(
                                    recordId = rec.metadata.id,
                                    workoutType = mapExerciseType(rec.exerciseType),
                                    startMs = rec.startTime.toEpochMilli(),
                                    endMs = rec.endTime.toEpochMilli(),
                                ),
                            )
                        }
                        val items = serializeRecord(rec, exerciseWindows)
                        metricBuffer.addAll(items)
                    }
                    pageToken = response.pageToken
                } while (pageToken != null && pageGuard < 20 && metricBuffer.size < perMetricLimit * 2)
            } catch (_: SecurityException) {
                // Skip individual metric if permission was revoked mid-flight
            } catch (_: Exception) {
                // Isolate single metric type failures so other metrics still sync
            }

            // Retain the most recent samples within this metric's dedicated budget
            val bounded = if (metricBuffer.size > perMetricLimit) {
                metricBuffer
                    .sortedBy { (it["measuredAtEpochMs"] as? Number)?.toLong() ?: 0L }
                    .takeLast(perMetricLimit)
            } else {
                metricBuffer
            }
            for (item in bounded) {
                serialized.add(item)
                val mType = item["metricType"]?.toString() ?: metric.key
                metricCounts[mType] = (metricCounts[mType] ?: 0) + 1
            }
        }

        return mapOf(
            "sdkStatus" to sdkStatus,
            "syncMode" to syncMode,
            "deviceTimezone" to deviceTimezone,
            "pulledAtEpochMs" to nowInstant.toEpochMilli(),
            "nextChangesToken" to freshToken,
            "grantedTypesSignature" to grantedTypesSig,
            "tokenExpiredRecovered" to tokenExpiredRecovered,
            "records" to serialized,
            "deletedRecordIds" to emptyList<String>(),
            "upsertedRecordIds" to upsertedIds.toList(),
            "metricCounts" to metricCounts,
            "grantedMetricKeys" to grantedMetricKeys,
        )
    }

    private data class ExerciseWindow(
        val recordId: String,
        val workoutType: String,
        val startMs: Long,
        val endMs: Long,
    )

    private fun serializeRecord(
        record: Record,
        exerciseWindows: List<ExerciseWindow>,
    ): List<Map<String, Any?>> {
        val prov = extractProvenance(record.metadata)
        val recordId = record.metadata.id.trim()
        if (recordId.isEmpty()) return emptyList()

        return when (record) {
            is HeartRateRecord -> {
                val out = mutableListOf<Map<String, Any?>>()
                for (sample in record.samples) {
                    val bpm = sample.beatsPerMinute.toInt()
                    if (bpm !in 20..300) continue
                    val tsMs = sample.time.toEpochMilli()
                    val matchedWorkout = exerciseWindows.firstOrNull {
                        tsMs in it.startMs..it.endMs
                    }
                    out.add(
                        baseRecordMap(
                            metricType = "heart_rate",
                            recordId = recordId,
                            sampleKey = "hc:hr:$recordId:$tsMs",
                            measuredAtEpochMs = tsMs,
                            prov = prov,
                        ) + mapOf(
                            "pulse" to bpm,
                            "workoutSessionId" to matchedWorkout?.let { "hc:exercise:${it.recordId}" },
                            "workoutType" to matchedWorkout?.workoutType,
                        ),
                    )
                }
                out
            }

            is RestingHeartRateRecord -> {
                val bpm = record.beatsPerMinute.toInt()
                if (bpm !in 20..300) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "resting_heart_rate",
                        recordId = recordId,
                        sampleKey = "hc:rhr:$recordId:$tsMs",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("pulse" to bpm),
                )
            }

            is OxygenSaturationRecord -> {
                val pct = record.percentage.value.roundToInt()
                if (pct !in 50..100) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "oxygen_saturation",
                        recordId = recordId,
                        sampleKey = "hc:spo2:$recordId:$tsMs",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("spo2" to pct),
                )
            }

            is BloodPressureRecord -> {
                val sys = record.systolic.inMillimetersOfMercury.roundToInt()
                val dia = record.diastolic.inMillimetersOfMercury.roundToInt()
                if (sys !in 40..300 || dia !in 20..200 || sys < dia) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "blood_pressure",
                        recordId = recordId,
                        sampleKey = "hc:bp:$recordId:$tsMs",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf(
                        "systolic" to sys,
                        "diastolic" to dia,
                    ),
                )
            }

            is SleepSessionRecord -> {
                val startMs = record.startTime.toEpochMilli()
                val endMs = record.endTime.toEpochMilli()
                if (endMs <= startMs) return emptyList()
                val totalSessionHours = (endMs - startMs) / 3_600_000.0
                if (totalSessionHours <= 0.0 || totalSessionHours > 24.0) return emptyList()

                var deepMs = 0L
                var remMs = 0L
                var lightMs = 0L
                var awakeMs = 0L
                var awakenings = 0

                for (stage in record.stages) {
                    val durMs = (stage.endTime.toEpochMilli() - stage.startTime.toEpochMilli()).coerceAtLeast(0L)
                    when (stage.stage) {
                        SleepSessionRecord.STAGE_TYPE_DEEP -> deepMs += durMs
                        SleepSessionRecord.STAGE_TYPE_REM -> remMs += durMs
                        SleepSessionRecord.STAGE_TYPE_LIGHT,
                        SleepSessionRecord.STAGE_TYPE_SLEEPING -> lightMs += durMs
                        SleepSessionRecord.STAGE_TYPE_AWAKE,
                        SleepSessionRecord.STAGE_TYPE_AWAKE_IN_BED,
                        SleepSessionRecord.STAGE_TYPE_OUT_OF_BED -> {
                            awakeMs += durMs
                            if (durMs > 0L) awakenings++
                        }
                    }
                }

                val hasStages = record.stages.isNotEmpty()
                val asleepHoursRaw = if (hasStages && (deepMs + remMs + lightMs) > 0L) {
                    (deepMs + remMs + lightMs) / 3_600_000.0
                } else {
                    totalSessionHours
                }
                val sleepHours = round2(asleepHoursRaw.coerceIn(0.05, 24.0))

                val map = LinkedHashMap<String, Any?>()
                map.putAll(
                    baseRecordMap(
                        metricType = "sleep",
                        recordId = recordId,
                        sampleKey = "hc:sleep:$recordId",
                        measuredAtEpochMs = endMs,
                        prov = prov,
                    ),
                )
                map["sleepStartEpochMs"] = startMs
                map["sleepEndEpochMs"] = endMs
                map["sleepHours"] = sleepHours
                if (hasStages) {
                    if (deepMs > 0L) map["deepHours"] = round2(deepMs / 3_600_000.0)
                    if (remMs > 0L) map["remHours"] = round2(remMs / 3_600_000.0)
                    if (lightMs > 0L) map["lightHours"] = round2(lightMs / 3_600_000.0)
                    if (awakeMs > 0L) map["awakeHours"] = round2(awakeMs / 3_600_000.0)
                    map["awakeningsCount"] = awakenings
                }
                listOf(map)
            }

            is StepsRecord -> {
                val count = record.count.toInt()
                if (count <= 0 || count > 300_000) return emptyList()
                val startMs = record.startTime.toEpochMilli()
                val endMs = record.endTime.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "steps",
                        recordId = recordId,
                        sampleKey = "hc:steps:$recordId",
                        measuredAtEpochMs = endMs,
                        prov = prov,
                    ) + mapOf(
                        "steps" to count,
                        "windowStartEpochMs" to startMs,
                        "windowEndEpochMs" to endMs,
                    ),
                )
            }

            is ExerciseSessionRecord -> {
                val startMs = record.startTime.toEpochMilli()
                val endMs = record.endTime.toEpochMilli()
                if (endMs <= startMs) return emptyList()
                val durationMin = ((endMs - startMs) / 60_000.0).roundToInt().coerceIn(1, 1440)
                listOf(
                    baseRecordMap(
                        metricType = "exercise",
                        recordId = recordId,
                        sampleKey = "hc:exercise:$recordId",
                        measuredAtEpochMs = endMs,
                        prov = prov,
                    ) + mapOf(
                        "workoutType" to mapExerciseType(record.exerciseType),
                        "workoutDurationMinutes" to durationMin,
                        "windowStartEpochMs" to startMs,
                        "windowEndEpochMs" to endMs,
                    ),
                )
            }

            is ActiveCaloriesBurnedRecord -> {
                val kcal = round1(record.energy.inKilocalories)
                if (kcal <= 0.0 || kcal > 25_000.0) return emptyList()
                val endMs = record.endTime.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "active_calories",
                        recordId = recordId,
                        sampleKey = "hc:active_cal:$recordId",
                        measuredAtEpochMs = endMs,
                        prov = prov,
                    ) + mapOf(
                        "activeCaloriesKcal" to kcal,
                        "windowStartEpochMs" to record.startTime.toEpochMilli(),
                        "windowEndEpochMs" to endMs,
                    ),
                )
            }

            is TotalCaloriesBurnedRecord -> {
                val kcal = round1(record.energy.inKilocalories)
                if (kcal <= 0.0 || kcal > 25_000.0) return emptyList()
                val endMs = record.endTime.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "total_calories",
                        recordId = recordId,
                        sampleKey = "hc:total_cal:$recordId",
                        measuredAtEpochMs = endMs,
                        prov = prov,
                    ) + mapOf(
                        "totalCaloriesKcal" to kcal,
                        "windowStartEpochMs" to record.startTime.toEpochMilli(),
                        "windowEndEpochMs" to endMs,
                    ),
                )
            }

            is RespiratoryRateRecord -> {
                val rate = round1(record.rate)
                if (rate < 4.0 || rate > 80.0) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "respiratory_rate",
                        recordId = recordId,
                        sampleKey = "hc:resp:$recordId:$tsMs",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("respiratoryRate" to rate),
                )
            }

            is SkinTemperatureRecord -> {
                val baselineC = record.baseline?.inCelsius ?: return emptyList()
                val tempC = if (record.deltas.isNotEmpty()) {
                    val avgDelta = record.deltas.map { it.delta.inCelsius }.average()
                    round2(baselineC + avgDelta)
                } else {
                    round2(baselineC)
                }
                if (tempC < 25.0 || tempC > 45.0) return emptyList()
                val endMs = record.endTime.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "skin_temperature",
                        recordId = recordId,
                        sampleKey = "hc:skin_temp:$recordId",
                        measuredAtEpochMs = endMs,
                        prov = prov,
                    ) + mapOf("skinTemperatureC" to tempC),
                )
            }

            is HeartRateVariabilityRmssdRecord -> {
                val rmssd = round1(record.heartRateVariabilityMillis)
                if (rmssd < 1.0 || rmssd > 500.0) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "hrv_rmssd",
                        recordId = recordId,
                        sampleKey = "hc:hrv:$recordId:$tsMs",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("hrvRmssdMs" to rmssd),
                )
            }

            is DistanceRecord -> {
                val meters = round1(record.distance.inMeters)
                if (meters < 0.0 || meters > 500_000.0) return emptyList()
                val endMs = record.endTime.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "distance",
                        recordId = recordId,
                        sampleKey = "hc:distance:$recordId",
                        measuredAtEpochMs = endMs,
                        prov = prov,
                    ) + mapOf(
                        "distanceMeters" to meters,
                        "windowStartEpochMs" to record.startTime.toEpochMilli(),
                        "windowEndEpochMs" to endMs,
                    ),
                )
            }

            is FloorsClimbedRecord -> {
                val floors = round2(record.floors)
                if (floors < 0.0 || floors > 5_000.0) return emptyList()
                val endMs = record.endTime.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "floors_climbed",
                        recordId = recordId,
                        sampleKey = "hc:floors:$recordId",
                        measuredAtEpochMs = endMs,
                        prov = prov,
                    ) + mapOf(
                        "floorsClimbed" to floors,
                        "windowStartEpochMs" to record.startTime.toEpochMilli(),
                        "windowEndEpochMs" to endMs,
                    ),
                )
            }

            is WeightRecord -> {
                val kg = round2(record.weight.inKilograms)
                if (kg < 2.0 || kg > 500.0) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "weight",
                        recordId = recordId,
                        sampleKey = "hc:weight:$recordId",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("weightKg" to kg),
                )
            }

            is HeightRecord -> {
                val cm = round1(record.height.inMeters * 100.0)
                if (cm < 30.0 || cm > 300.0) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "height",
                        recordId = recordId,
                        sampleKey = "hc:height:$recordId",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("heightCm" to cm),
                )
            }

            is BodyFatRecord -> {
                val pct = round2(record.percentage.value)
                if (pct < 0.0 || pct > 100.0) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "body_fat",
                        recordId = recordId,
                        sampleKey = "hc:body_fat:$recordId",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("bodyFatPct" to pct),
                )
            }

            is LeanBodyMassRecord -> {
                val kg = round2(record.mass.inKilograms)
                if (kg <= 0.0 || kg > 400.0) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "lean_body_mass",
                        recordId = recordId,
                        sampleKey = "hc:lean_body_mass:$recordId",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("fatFreeMassKg" to kg),
                )
            }

            is BodyWaterMassRecord -> {
                val liters = round2(record.mass.inKilograms)
                if (liters <= 0.0 || liters > 250.0) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "body_water_mass",
                        recordId = recordId,
                        sampleKey = "hc:body_water:$recordId",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("totalBodyWaterL" to liters),
                )
            }

            is BasalMetabolicRateRecord -> {
                val kcal = record.basalMetabolicRate.inKilocaloriesPerDay.roundToInt()
                if (kcal < 200 || kcal > 15_000) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "basal_metabolic_rate",
                        recordId = recordId,
                        sampleKey = "hc:bmr:$recordId",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("basalMetabolicRateKcal" to kcal),
                )
            }

            is NutritionRecord -> {
                val nut = LinkedHashMap<String, Any>()
                record.energy?.inKilocalories?.takeIf { it >= 0.0 }?.let { nut["calories_kcal"] = round1(it) }
                record.protein?.inGrams?.takeIf { it >= 0.0 }?.let { nut["protein_g"] = round2(it) }
                record.totalCarbohydrate?.inGrams?.takeIf { it >= 0.0 }?.let { nut["carbohydrate_g"] = round2(it) }
                record.totalFat?.inGrams?.takeIf { it >= 0.0 }?.let { nut["total_fat_g"] = round2(it) }
                record.saturatedFat?.inGrams?.takeIf { it >= 0.0 }?.let { nut["saturated_fat_g"] = round2(it) }
                record.polyunsaturatedFat?.inGrams?.takeIf { it >= 0.0 }?.let { nut["polysaturated_fat_g"] = round2(it) }
                record.monounsaturatedFat?.inGrams?.takeIf { it >= 0.0 }?.let { nut["monosaturated_fat_g"] = round2(it) }
                record.transFat?.inGrams?.takeIf { it >= 0.0 }?.let { nut["trans_fat_g"] = round2(it) }
                record.dietaryFiber?.inGrams?.takeIf { it >= 0.0 }?.let { nut["dietary_fiber_g"] = round2(it) }
                record.sugar?.inGrams?.takeIf { it >= 0.0 }?.let { nut["sugar_g"] = round2(it) }
                record.cholesterol?.inMilligrams?.takeIf { it >= 0.0 }?.let { nut["cholesterol_mg"] = round2(it) }
                record.sodium?.inMilligrams?.takeIf { it >= 0.0 }?.let { nut["sodium_mg"] = round2(it) }
                record.potassium?.inMilligrams?.takeIf { it >= 0.0 }?.let { nut["potassium_mg"] = round2(it) }
                record.calcium?.inMilligrams?.takeIf { it >= 0.0 }?.let { nut["calcium_mg"] = round2(it) }
                record.iron?.inMilligrams?.takeIf { it >= 0.0 }?.let { nut["iron_mg"] = round2(it) }
                record.vitaminA?.inMicrograms?.takeIf { it >= 0.0 }?.let { nut["vitamin_a_ug"] = round2(it) }
                record.vitaminC?.inMilligrams?.takeIf { it >= 0.0 }?.let { nut["vitamin_c_mg"] = round2(it) }
                record.caffeine?.inMilligrams?.takeIf { it >= 0.0 }?.let { nut["caffeine_mg"] = round2(it) }
                if (nut.isEmpty()) return emptyList()
                val endMs = record.endTime.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "nutrition",
                        recordId = recordId,
                        sampleKey = "hc:nutrition:$recordId",
                        measuredAtEpochMs = endMs,
                        prov = prov,
                    ) + mapOf(
                        "nutrition" to nut,
                        "windowStartEpochMs" to record.startTime.toEpochMilli(),
                        "windowEndEpochMs" to endMs,
                    ),
                )
            }

            is HydrationRecord -> {
                val ml = round1(record.volume.inMilliliters)
                if (ml < 0.0 || ml > 50_000.0) return emptyList()
                val endMs = record.endTime.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "hydration",
                        recordId = recordId,
                        sampleKey = "hc:hydration:$recordId",
                        measuredAtEpochMs = endMs,
                        prov = prov,
                    ) + mapOf(
                        "waterIntakeMl" to ml,
                        "windowStartEpochMs" to record.startTime.toEpochMilli(),
                        "windowEndEpochMs" to endMs,
                    ),
                )
            }

            is BodyTemperatureRecord -> {
                val tempC = round2(record.temperature.inCelsius)
                if (tempC < 30.0 || tempC > 45.0) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "body_temperature",
                        recordId = recordId,
                        sampleKey = "hc:body_temp:$recordId",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("bodyTemperatureC" to tempC),
                )
            }

            is BloodGlucoseRecord -> {
                val mmol = round2(record.level.inMillimolesPerLiter)
                if (mmol <= 0.0 || mmol > 60.0) return emptyList()
                val tsMs = record.time.toEpochMilli()
                listOf(
                    baseRecordMap(
                        metricType = "blood_glucose",
                        recordId = recordId,
                        sampleKey = "hc:glucose:$recordId",
                        measuredAtEpochMs = tsMs,
                        prov = prov,
                    ) + mapOf("bloodGlucoseMmolL" to mmol),
                )
            }

            else -> emptyList()
        }
    }

    private fun baseRecordMap(
        metricType: String,
        recordId: String,
        sampleKey: String,
        measuredAtEpochMs: Long,
        prov: RecordProvenance,
    ): Map<String, Any?> = mapOf(
        "metricType" to metricType,
        "hcRecordId" to recordId,
        "sampleKey" to sampleKey,
        "measuredAtEpochMs" to measuredAtEpochMs,
        "lastModifiedEpochMs" to prov.lastModifiedEpochMs,
        "dataOrigin" to prov.dataOrigin,
        "recordingMethod" to prov.recordingMethod,
        "deviceType" to prov.deviceType,
        "deviceManufacturer" to prov.deviceManufacturer,
        "deviceModel" to prov.deviceModel,
        "hardwareOriginVerified" to prov.hardwareOriginVerified,
    )

    fun extractProvenance(metadata: Metadata): RecordProvenance {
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
        val cleanModel = device?.model?.trim()
        val hasValidWearableModel = !cleanModel.isNullOrEmpty() &&
            !cleanModel.equals("unknown", ignoreCase = true) &&
            deviceType != "phone" &&
            deviceType != "unknown"
        val verifiedHardware = (
            deviceType == "watch" ||
                deviceType == "fitness_band" ||
                deviceType == "chest_strap" ||
                deviceType == "ring" ||
                hasValidWearableModel
            ) && recordingMethod != "manual_entry"

        return RecordProvenance(
            dataOrigin = metadata.dataOrigin.packageName,
            recordingMethod = recordingMethod,
            deviceType = deviceType,
            deviceManufacturer = device?.manufacturer,
            deviceModel = device?.model,
            hardwareOriginVerified = verifiedHardware,
            lastModifiedEpochMs = metadata.lastModifiedTime.toEpochMilli(),
        )
    }

    private fun mapExerciseType(exerciseType: Int): String {
        return when (exerciseType) {
            ExerciseSessionRecord.EXERCISE_TYPE_WALKING -> "walking"
            ExerciseSessionRecord.EXERCISE_TYPE_RUNNING,
            ExerciseSessionRecord.EXERCISE_TYPE_RUNNING_TREADMILL -> "running"
            ExerciseSessionRecord.EXERCISE_TYPE_BIKING,
            ExerciseSessionRecord.EXERCISE_TYPE_BIKING_STATIONARY -> "cycling"
            ExerciseSessionRecord.EXERCISE_TYPE_SWIMMING_OPEN_WATER,
            ExerciseSessionRecord.EXERCISE_TYPE_SWIMMING_POOL -> "swimming"
            ExerciseSessionRecord.EXERCISE_TYPE_STRENGTH_TRAINING,
            ExerciseSessionRecord.EXERCISE_TYPE_WEIGHTLIFTING -> "strength_training"
            ExerciseSessionRecord.EXERCISE_TYPE_HIKING -> "hiking"
            ExerciseSessionRecord.EXERCISE_TYPE_YOGA -> "yoga"
            ExerciseSessionRecord.EXERCISE_TYPE_ELLIPTICAL -> "elliptical"
            ExerciseSessionRecord.EXERCISE_TYPE_ROWING,
            ExerciseSessionRecord.EXERCISE_TYPE_ROWING_MACHINE -> "rowing"
            ExerciseSessionRecord.EXERCISE_TYPE_HIGH_INTENSITY_INTERVAL_TRAINING -> "hiit"
            ExerciseSessionRecord.EXERCISE_TYPE_PILATES -> "pilates"
            else -> "workout"
        }
    }

    private fun round1(v: Double): Double = round(v * 10.0) / 10.0
    private fun round2(v: Double): Double = round(v * 100.0) / 100.0
}
