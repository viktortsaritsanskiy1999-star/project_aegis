package com.hai.aegis.health

import android.app.Activity
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import com.samsung.android.sdk.health.data.HealthDataService
import com.samsung.android.sdk.health.data.HealthDataStore
import com.samsung.android.sdk.health.data.data.ChangeType
import com.samsung.android.sdk.health.data.data.HealthDataPoint
import com.samsung.android.sdk.health.data.data.entries.ExerciseSession
import com.samsung.android.sdk.health.data.data.entries.OxygenSaturation
import com.samsung.android.sdk.health.data.data.entries.SkinTemperature
import com.samsung.android.sdk.health.data.data.entries.SleepSession
import com.samsung.android.sdk.health.data.error.AuthorizationException
import com.samsung.android.sdk.health.data.error.ErrorCode
import com.samsung.android.sdk.health.data.error.HealthDataException
import com.samsung.android.sdk.health.data.permission.AccessType
import com.samsung.android.sdk.health.data.permission.Permission
import com.samsung.android.sdk.health.data.request.DataType
import com.samsung.android.sdk.health.data.request.DataTypes
import com.samsung.android.sdk.health.data.request.IdFilter
import com.samsung.android.sdk.health.data.request.InstantTimeFilter
import com.samsung.android.sdk.health.data.request.LocalDateFilter
import com.samsung.android.sdk.health.data.request.LocalTimeFilter
import com.samsung.android.sdk.health.data.request.LocalTimeGroup
import com.samsung.android.sdk.health.data.request.LocalTimeGroupUnit
import com.samsung.android.sdk.health.data.request.Ordering
import kotlinx.coroutines.CancellationException
import org.json.JSONObject
import java.time.Instant
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.temporal.ChronoUnit
import kotlin.math.round
import kotlin.math.roundToInt

/**
 * HR-04 Phase 3 — Production Phone-only Samsung Health Data SDK 1.1.0 Read-Only Sync Adapter.
 *
 * Guarantees:
 * - Strictly READ-ONLY (`AccessType.READ` only; zero insert/update/delete calls).
 * - Zero GPS routes (`EXERCISE_LOCATION` excluded; `ExerciseSession.route` never accessed).
 * - Zero HR / BP / Sleep Apnea / IHRN / UserProfile / Goal requests (Sensor SDK owns HR-01..HR-03A).
 * - On API < 29, Samsung Health missing/<6.30.2, `2003 ERR_ACCESS_CONTROL`, or missing permissions,
 *   returns structured fallback signal so Health Connect takes over automatically without ever
 *   demanding Developer Mode from end users.
 * - Carbon High MEDIUM-1 fixed: `Sleep.Associates` only requests associates whose READ permissions
 *   were actually granted.
 */
object SamsungHealthDataSyncAdapter {

    private val HOUR_BUCKET_FMT: DateTimeFormatter = DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH")

    val APPROVED_DATA_TYPES: Map<String, DataType> = linkedMapOf(
        "SLEEP" to DataTypes.SLEEP,
        "ENERGY_SCORE" to DataTypes.ENERGY_SCORE,
        "STEPS" to DataTypes.STEPS,
        "ACTIVITY_SUMMARY" to DataTypes.ACTIVITY_SUMMARY,
        "FLOORS_CLIMBED" to DataTypes.FLOORS_CLIMBED,
        "EXERCISE" to DataTypes.EXERCISE,
        "BODY_COMPOSITION" to DataTypes.BODY_COMPOSITION,
        "NUTRITION" to DataTypes.NUTRITION,
        "WATER_INTAKE" to DataTypes.WATER_INTAKE,
        "SKIN_TEMPERATURE" to DataTypes.SKIN_TEMPERATURE,
        "BODY_TEMPERATURE" to DataTypes.BODY_TEMPERATURE,
        "BLOOD_OXYGEN" to DataTypes.BLOOD_OXYGEN,
        "BLOOD_GLUCOSE" to DataTypes.BLOOD_GLUCOSE,
    )

    fun buildReadOnlyPermissions(): Set<Permission> {
        val perms = APPROVED_DATA_TYPES.entries.map { (key, dt) ->
            check(key in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
            check(key !in HealthMetricsSyncConfig.DENIED_DATA_SDK_KEYS)
            Permission.of(dt, AccessType.READ)
        }.toSet()
        check(perms.all { it.accessType == AccessType.READ })
        return perms
    }

    data class MetricDelta(
        val dataTypeKey: String,
        val measurements: List<JSONObject>,
        val deletedExternalIds: List<String>,
        val candidateCursorUtcMs: Long?,
        val newBucketFingerprints: Map<String, String> = emptyMap(),
    )

    data class DataSdkPullOutcome(
        val available: Boolean,
        val activeMetricKeys: Set<String>,
        val deltas: List<MetricDelta>,
        val fallbackRequired: Boolean,
        val errorCode: Int? = null,
        val errorSummary: String? = null,
    )

    fun isPlatformSupported(context: Context): Pair<Boolean, String?> {
        if (Build.VERSION.SDK_INT < HealthMetricsSyncConfig.MIN_ANDROID_SDK_INT_FOR_DATA_SDK) {
            return Pair(false, "android_api_${Build.VERSION.SDK_INT}_below_29")
        }
        val ver = querySamsungHealthVersion(context)
            ?: return Pair(false, "samsung_health_not_installed")
        if (!HealthMetricsSyncConfig.isVersionAtLeast(ver)) {
            return Pair(false, "samsung_health_version_${ver}_below_${HealthMetricsSyncConfig.MIN_SAMSUNG_HEALTH_VERSION}")
        }
        return Pair(true, null)
    }

    suspend fun getStatus(context: Context): Map<String, Any?> {
        val (supported, reason) = isPlatformSupported(context)
        if (!supported) {
            return mapOf(
                "available" to false,
                "reason" to (reason ?: "unsupported"),
                "grantedKeys" to emptyList<String>(),
                "totalApprovedTypes" to APPROVED_DATA_TYPES.size,
                "fallbackRecommended" to true,
            )
        }
        return try {
            val store = HealthDataService.getStore(context.applicationContext)
            val granted = store.getGrantedPermissions(buildReadOnlyPermissions())
            val grantedKeys = APPROVED_DATA_TYPES.entries
                .filter { (_, dt) -> granted.any { it.dataType == dt } }
                .map { it.key }
            mapOf(
                "available" to true,
                "samsungHealthVersion" to querySamsungHealthVersion(context),
                "grantedKeys" to grantedKeys,
                "grantedCount" to grantedKeys.size,
                "totalApprovedTypes" to APPROVED_DATA_TYPES.size,
                "fallbackRecommended" to (grantedKeys.size < APPROVED_DATA_TYPES.size),
            )
        } catch (ce: CancellationException) {
            throw ce
        } catch (t: Throwable) {
            val code = (t as? HealthDataException)?.errorCode
            mapOf(
                "available" to false,
                "errorCode" to code,
                "errorClass" to t::class.java.simpleName,
                "reason" to (t.message ?: t.toString()).take(200),
                "fallbackRecommended" to true,
            )
        }
    }

    suspend fun requestReadOnlyPermissions(activity: Activity): Map<String, Any?> {
        val (supported, reason) = isPlatformSupported(activity)
        if (!supported) {
            return mapOf("available" to false, "reason" to (reason ?: "unsupported"), "grantedKeys" to emptyList<String>())
        }
        return try {
            val store = HealthDataService.getStore(activity.applicationContext)
            val perms = buildReadOnlyPermissions()
            val granted = store.requestPermissions(perms, activity)
            val grantedKeys = APPROVED_DATA_TYPES.entries
                .filter { (_, dt) -> granted.any { it.dataType == dt } }
                .map { it.key }
            mapOf(
                "available" to true,
                "grantedKeys" to grantedKeys,
                "grantedCount" to grantedKeys.size,
                "totalApprovedTypes" to perms.size,
            )
        } catch (ce: CancellationException) {
            throw ce
        } catch (t: Throwable) {
            val code = (t as? HealthDataException)?.errorCode
            mapOf(
                "available" to false,
                "errorCode" to code,
                "errorClass" to t::class.java.simpleName,
                "reason" to (t.message ?: t.toString()).take(200),
                "fallbackRecommended" to true,
            )
        }
    }

    /**
     * Pulls incremental changes (`readChanges`) and hourly aggregate deltas (`STEPS`, `ACTIVITY_SUMMARY`)
     * directly from Samsung Health without writing any data.
     */
    suspend fun pullDeltas(
        context: Context,
        session: HealthMetricsCursorStore.SessionBinding,
        cursorState: HealthMetricsCursorStore.CursorState,
    ): DataSdkPullOutcome {
        val (supported, reason) = isPlatformSupported(context)
        if (!supported) {
            return DataSdkPullOutcome(
                available = false,
                activeMetricKeys = emptySet(),
                deltas = emptyList(),
                fallbackRequired = true,
                errorSummary = reason,
            )
        }

        val store: HealthDataStore
        val grantedKeys: Set<String>
        try {
            store = HealthDataService.getStore(context.applicationContext)
            val granted = store.getGrantedPermissions(buildReadOnlyPermissions())
            grantedKeys = APPROVED_DATA_TYPES.entries
                .filter { (_, dt) -> granted.any { it.dataType == dt } }
                .map { it.key }
                .toSet()
        } catch (ce: CancellationException) {
            throw ce
        } catch (t: Throwable) {
            val code = (t as? HealthDataException)?.errorCode
            val isPolicy2003 = code == ErrorCode.ERR_ACCESS_CONTROL || t is AuthorizationException
            return DataSdkPullOutcome(
                available = false,
                activeMetricKeys = emptySet(),
                deltas = emptyList(),
                fallbackRequired = true,
                errorCode = code,
                errorSummary = if (isPolicy2003) "ERR_ACCESS_CONTROL($code): fallback_to_hc" else "${t::class.java.simpleName}($code): ${t.message}".take(180),
            )
        }

        if (grantedKeys.isEmpty()) {
            return DataSdkPullOutcome(
                available = true,
                activeMetricKeys = emptySet(),
                deltas = emptyList(),
                fallbackRequired = true,
                errorSummary = "no_data_sdk_read_permissions_granted",
            )
        }

        val nowInstant = Instant.now()
        val nowMs = nowInstant.toEpochMilli()
        val nowLocal = LocalDateTime.now()
        val activeKeys = linkedSetOf<String>()
        val deltas = mutableListOf<MetricDelta>()
        var anyMetricFallbackNeeded = grantedKeys.size < APPROVED_DATA_TYPES.size

        for (key in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS) {
            if (key !in grantedKeys) continue
            try {
                val delta = when (key) {
                    "STEPS" -> pullStepsHourlyDelta(store, session, cursorState, nowLocal)
                    "ACTIVITY_SUMMARY" -> pullActivitySummaryHourlyDelta(store, session, cursorState, nowLocal)
                    "SLEEP" -> pullSleepDelta(store, session, cursorState, grantedKeys, nowInstant, nowMs, nowLocal)
                    "ENERGY_SCORE" -> pullEnergyScoreDelta(store, session, cursorState, nowInstant, nowMs)
                    "FLOORS_CLIMBED" -> pullChangeReadableDelta(store, DataTypes.FLOORS_CLIMBED, key, "shds:floors:", session, cursorState, nowInstant, nowMs, nowLocal) { dp -> mapFloorsPoint(session, dp) }
                    "EXERCISE" -> pullChangeReadableDelta(store, DataTypes.EXERCISE, key, "shds:exercise:", session, cursorState, nowInstant, nowMs, nowLocal) { dp -> mapExercisePoint(session, dp) }
                    "BODY_COMPOSITION" -> pullChangeReadableDelta(store, DataTypes.BODY_COMPOSITION, key, "shds:body_comp:", session, cursorState, nowInstant, nowMs, nowLocal) { dp -> mapBodyCompositionPoint(session, dp) }
                    "NUTRITION" -> pullChangeReadableDelta(store, DataTypes.NUTRITION, key, "shds:nutrition:", session, cursorState, nowInstant, nowMs, nowLocal) { dp -> mapNutritionPoint(session, dp) }
                    "WATER_INTAKE" -> pullChangeReadableDelta(store, DataTypes.WATER_INTAKE, key, "shds:water:", session, cursorState, nowInstant, nowMs, nowLocal) { dp -> mapWaterPoint(session, dp) }
                    "SKIN_TEMPERATURE" -> pullChangeReadableDelta(store, DataTypes.SKIN_TEMPERATURE, key, "shds:skin_temp:", session, cursorState, nowInstant, nowMs, nowLocal) { dp -> mapSkinTempPoint(session, dp) }
                    "BODY_TEMPERATURE" -> pullChangeReadableDelta(store, DataTypes.BODY_TEMPERATURE, key, "shds:body_temp:", session, cursorState, nowInstant, nowMs, nowLocal) { dp -> mapBodyTempPoint(session, dp) }
                    "BLOOD_OXYGEN" -> pullChangeReadableDelta(store, DataTypes.BLOOD_OXYGEN, key, "shds:spo2:", session, cursorState, nowInstant, nowMs, nowLocal) { dp -> mapBloodOxygenPoint(session, dp) }
                    "BLOOD_GLUCOSE" -> pullChangeReadableDelta(store, DataTypes.BLOOD_GLUCOSE, key, "shds:glucose:", session, cursorState, nowInstant, nowMs, nowLocal) { dp -> mapBloodGlucosePoint(session, dp) }
                    else -> null
                }
                if (delta != null) {
                    activeKeys.add(key)
                    deltas.add(delta)
                }
            } catch (_: Throwable) {
                anyMetricFallbackNeeded = true
            }
        }

        return DataSdkPullOutcome(
            available = true,
            activeMetricKeys = activeKeys,
            deltas = deltas,
            fallbackRequired = anyMetricFallbackNeeded,
        )
    }

    private suspend fun pullStepsHourlyDelta(
        store: HealthDataStore,
        session: HealthMetricsCursorStore.SessionBinding,
        cursorState: HealthMetricsCursorStore.CursorState,
        nowLocal: LocalDateTime,
    ): MetricDelta {
        val startLocal = nowLocal.minusHours(HealthMetricsSyncConfig.AGGREGATE_ROLLING_LOOKBACK_HOURS)
            .truncatedTo(ChronoUnit.HOURS)
        val req = DataType.StepsType.TOTAL.requestBuilder
            .setLocalTimeFilterWithGroup(
                LocalTimeFilter.of(startLocal, nowLocal),
                LocalTimeGroup.of(LocalTimeGroupUnit.HOURLY, 1),
            )
            .build()
        val dataList = store.aggregateData(req).dataList
        val currentBuckets = linkedMapOf<String, String>()
        val payloadByBucket = linkedMapOf<String, JSONObject>()
        val zone = ZoneId.systemDefault()

        val nowMs = System.currentTimeMillis()
        for (agg in dataList) {
            val count = (agg.value ?: continue).toInt()
            if (count < 0 || count > 300_000) continue
            val clampedMs = HealthMetricsSyncConfig.clampOngoingIntervalMeasuredAt(
                startEpochMs = agg.startTime.toEpochMilli(),
                endEpochMs = agg.endTime.toEpochMilli(),
                nowEpochMs = nowMs,
            )
            if (!HealthMetricsSyncConfig.passesCycleFloor(clampedMs, session.cycleFloorUtcMs)) continue
            val hourTag = agg.getStartLocalDateTime().format(HOUR_BUCKET_FMT)
            val extId = "shds:steps:$hourTag"
            val fp = "steps:$count"
            currentBuckets[extId] = fp
            val offsetStr = zone.rules.getOffset(agg.endTime).id
            payloadByBucket[extId] = buildMeasurementEnvelope(
                session = session,
                measuredAtIso = Instant.ofEpochMilli(clampedMs).toString(),
                note = "samsung_health_data_sdk_steps_hourly",
                rawMetadata = JSONObject().apply {
                    put("canonical_metric", "steps")
                    put("unit", "count")
                    put("aggregation_semantics", "interval")
                    put("steps", count)
                    put("step_record_id", extId)
                    put("steps_window_start", agg.startTime.toString())
                    put("steps_window_end", agg.endTime.toString())
                    put("window_start", agg.startTime.toString())
                    put("window_end", agg.endTime.toString())
                    put("zone_offset", offsetStr)
                    put("external_record_id", extId)
                    put("idempotency_key", HealthMetricsSyncConfig.buildIdempotencyKey(session.cycleId, extId, fp))
                    put("transport_origin", HealthMetricsSyncConfig.TRANSPORT_ORIGIN_DATA_SDK)
                    put("data_source", HealthMetricsSyncConfig.SAMSUNG_HEALTH_PACKAGE)
                    put("replace_by_external_record_id", true)
                },
            )
        }

        val deltas = HealthMetricsSyncConfig.diffHourlyBuckets(cursorState.bucketFingerprints, currentBuckets)
        val outMeasurements = deltas.mapNotNull { payloadByBucket[it.bucketKey] }
        val newFps = deltas.associate { it.bucketKey to it.fingerprint }
        return MetricDelta(
            dataTypeKey = "STEPS",
            measurements = outMeasurements,
            deletedExternalIds = emptyList(),
            candidateCursorUtcMs = null,
            newBucketFingerprints = newFps,
        )
    }

    private suspend fun pullActivitySummaryHourlyDelta(
        store: HealthDataStore,
        session: HealthMetricsCursorStore.SessionBinding,
        cursorState: HealthMetricsCursorStore.CursorState,
        nowLocal: LocalDateTime,
    ): MetricDelta {
        val startLocal = nowLocal.minusHours(HealthMetricsSyncConfig.AGGREGATE_ROLLING_LOOKBACK_HOURS)
            .truncatedTo(ChronoUnit.HOURS)
        val filter = LocalTimeFilter.of(startLocal, nowLocal)
        val group = LocalTimeGroup.of(LocalTimeGroupUnit.HOURLY, 1)
        val zone = ZoneId.systemDefault()

        val currentBuckets = linkedMapOf<String, String>()
        val payloadByBucket = linkedMapOf<String, JSONObject>()

        val nowMs = System.currentTimeMillis()
        fun registerBucket(
            opKey: String,
            extraKey: String,
            unit: String,
            value: Double,
            startInst: Instant,
            endInst: Instant,
            startLdt: LocalDateTime,
        ) {
            if (!value.isFinite() || value < 0.0) return
            val clampedMs = HealthMetricsSyncConfig.clampOngoingIntervalMeasuredAt(
                startEpochMs = startInst.toEpochMilli(),
                endEpochMs = endInst.toEpochMilli(),
                nowEpochMs = nowMs,
            )
            if (!HealthMetricsSyncConfig.passesCycleFloor(clampedMs, session.cycleFloorUtcMs)) return
            val rounded = round(value * 100.0) / 100.0
            val hourTag = startLdt.format(HOUR_BUCKET_FMT)
            val extId = "shds:activity_summary:$opKey:$hourTag"
            val fp = "$opKey:$rounded"
            currentBuckets[extId] = fp
            val offsetStr = zone.rules.getOffset(endInst).id
            payloadByBucket[extId] = buildMeasurementEnvelope(
                session = session,
                measuredAtIso = Instant.ofEpochMilli(clampedMs).toString(),
                note = "samsung_health_data_sdk_activity_hourly",
                rawMetadata = JSONObject().apply {
                    put("canonical_metric", "activity_summary")
                    put("unit", unit)
                    put("aggregation_semantics", "interval")
                    put("window_start", startInst.toString())
                    put("window_end", endInst.toString())
                    put("zone_offset", offsetStr)
                    put("external_record_id", extId)
                    put("idempotency_key", HealthMetricsSyncConfig.buildIdempotencyKey(session.cycleId, extId, fp))
                    put("transport_origin", HealthMetricsSyncConfig.TRANSPORT_ORIGIN_DATA_SDK)
                    put("data_source", HealthMetricsSyncConfig.SAMSUNG_HEALTH_PACKAGE)
                    put("replace_by_external_record_id", true)
                    if (extraKey == "distance_meters") put("distance_meters", rounded)
                    if (extraKey == "active_time_seconds") put("active_time_seconds", rounded)
                    put("extra_metrics", JSONObject().apply {
                        put(extraKey, JSONObject().apply {
                            put("value", rounded)
                            put("unit", unit)
                        })
                    })
                },
            )
        }

        store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_ACTIVE_CALORIES_BURNED.requestBuilder
                .setLocalTimeFilterWithGroup(filter, group).build(),
        ).dataList.forEach { agg ->
            agg.value?.toDouble()?.let { v ->
                if (v <= 25_000.0) registerBucket("active_cal", "active_calories_kcal", "kcal", v, agg.startTime, agg.endTime, agg.getStartLocalDateTime())
            }
        }

        store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_CALORIES_BURNED.requestBuilder
                .setLocalTimeFilterWithGroup(filter, group).build(),
        ).dataList.forEach { agg ->
            agg.value?.toDouble()?.let { v ->
                if (v <= 25_000.0) registerBucket("total_cal", "total_calories_kcal", "kcal", v, agg.startTime, agg.endTime, agg.getStartLocalDateTime())
            }
        }

        store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_DISTANCE.requestBuilder
                .setLocalTimeFilterWithGroup(filter, group).build(),
        ).dataList.forEach { agg ->
            agg.value?.toDouble()?.let { v ->
                if (v <= 500_000.0) registerBucket("distance", "distance_meters", "m", v, agg.startTime, agg.endTime, agg.getStartLocalDateTime())
            }
        }

        store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_ACTIVE_TIME.requestBuilder
                .setLocalTimeFilterWithGroup(filter, group).build(),
        ).dataList.forEach { agg ->
            agg.value?.seconds?.toDouble()?.let { v ->
                if (v <= 86_400.0) registerBucket("active_time", "active_time_seconds", "seconds", v, agg.startTime, agg.endTime, agg.getStartLocalDateTime())
            }
        }

        val deltas = HealthMetricsSyncConfig.diffHourlyBuckets(cursorState.bucketFingerprints, currentBuckets)
        val outMeasurements = deltas.mapNotNull { payloadByBucket[it.bucketKey] }
        val newFps = deltas.associate { it.bucketKey to it.fingerprint }
        return MetricDelta(
            dataTypeKey = "ACTIVITY_SUMMARY",
            measurements = outMeasurements,
            deletedExternalIds = emptyList(),
            candidateCursorUtcMs = null,
            newBucketFingerprints = newFps,
        )
    }

    private suspend fun pullSleepDelta(
        store: HealthDataStore,
        session: HealthMetricsCursorStore.SessionBinding,
        cursorState: HealthMetricsCursorStore.CursorState,
        grantedKeys: Set<String>,
        nowInstant: Instant,
        nowMs: Long,
        nowLocal: LocalDateTime,
    ): MetricDelta {
        val baseDelta = pullChangeReadableDelta(
            store = store,
            dataType = DataTypes.SLEEP,
            dataTypeKey = "SLEEP",
            extPrefix = "shds:sleep:",
            session = session,
            cursorState = cursorState,
            nowInstant = nowInstant,
            nowMs = nowMs,
            nowLocal = nowLocal,
        ) { dp -> mapSleepPoint(session, dp) }

        // Carbon High MEDIUM-1 fix: query Sleep.Associates ONLY for associate types actually granted!
        val grantedAssociates = HealthMetricsSyncConfig.selectGrantedSleepAssociates(grantedKeys)
        if (grantedAssociates.isEmpty() || baseDelta.measurements.isEmpty()) {
            return baseDelta
        }

        val sleepUids = baseDelta.measurements.mapNotNull { item ->
            val ext = item.optJSONObject("raw_metadata")?.optString("external_record_id", "").orEmpty()
            ext.removePrefix("shds:sleep:").takeIf { it.isNotBlank() && ext.startsWith("shds:sleep:") }
        }.distinct().take(10)

        if (sleepUids.isEmpty()) return baseDelta

        val assocMeasurements = mutableListOf<JSONObject>()
        try {
            val idBuilder = IdFilter.builder()
            sleepUids.forEach { idBuilder.addDataUid(it) }
            val assocBuilder = DataTypes.SLEEP.associatedReadRequestBuilder.setIdFilter(idBuilder.build())
            if ("BLOOD_OXYGEN" in grantedAssociates) {
                assocBuilder.addAssociatedDataType(DataType.SleepType.Associates.BLOOD_OXYGEN)
            }
            if ("SKIN_TEMPERATURE" in grantedAssociates) {
                assocBuilder.addAssociatedDataType(DataType.SleepType.Associates.SKIN_TEMPERATURE)
            }
            val assocList = store.readAssociatedData(assocBuilder.build()).dataList
            for (adp in assocList) {
                val sleepUid = adp.uid
                if ("BLOOD_OXYGEN" in grantedAssociates) {
                    adp.getDataPointOf(DataTypes.BLOOD_OXYGEN)?.forEach { dp ->
                        mapBloodOxygenPoint(session, dp, associatedSleepUid = sleepUid)?.let { assocMeasurements.add(it) }
                    }
                }
                if ("SKIN_TEMPERATURE" in grantedAssociates) {
                    adp.getDataPointOf(DataTypes.SKIN_TEMPERATURE)?.forEach { dp ->
                        mapSkinTempPoint(session, dp, associatedSleepUid = sleepUid)?.let { assocMeasurements.add(it) }
                    }
                }
            }
        } catch (_: Throwable) {
            // Associated data errors never drop primary Sleep records
        }

        return baseDelta.copy(measurements = baseDelta.measurements + assocMeasurements)
    }

    private suspend fun pullEnergyScoreDelta(
        store: HealthDataStore,
        session: HealthMetricsCursorStore.SessionBinding,
        cursorState: HealthMetricsCursorStore.CursorState,
        nowInstant: Instant,
        nowMs: Long,
    ): MetricDelta {
        val prevCursor = cursorState.metricCursorsUtcMs["ENERGY_SCORE"]
        val measurements = mutableListOf<JSONObject>()
        val deletedIds = linkedSetOf<String>()

        if (!HealthMetricsSyncConfig.isCursorExpiredOrMissing(prevCursor, nowMs)) {
            val ok = runCatching {
                readAllChanges(store, DataTypes.ENERGY_SCORE, Instant.ofEpochMilli(prevCursor!!), nowInstant) { ch ->
                    when (ch.changeType) {
                        ChangeType.DELETE -> ch.deleteDataUid?.takeIf { it.isNotBlank() }?.let { deletedIds.add("shds:energy_score:$it") }
                        ChangeType.UPSERT -> (ch.upsertDataPoint as? HealthDataPoint)?.let { dp ->
                            mapEnergyScorePoint(session, dp)?.let { measurements.add(it) }
                        }
                    }
                }
            }.isSuccess
            if (ok) {
                return MetricDelta("ENERGY_SCORE", measurements, deletedIds.toList(), nowMs)
            }
            measurements.clear()
            deletedIds.clear()
        }

        // Bootstrap or expired-cursor recovery via LocalDateBuilder
        val startDate = LocalDate.now().minusDays(HealthMetricsSyncConfig.BOOTSTRAP_LOOKBACK_DAYS)
        val endDate = LocalDate.now().plusDays(1)
        val req = DataTypes.ENERGY_SCORE.readDataRequestBuilder
            .setLocalDateFilter(LocalDateFilter.of(startDate, endDate))
            .setOrdering(Ordering.DESC)
            .setLimit(30)
            .build()
        store.readData(req).dataList.forEach { dp ->
            mapEnergyScorePoint(session, dp)?.let { measurements.add(it) }
        }
        return MetricDelta("ENERGY_SCORE", measurements, emptyList(), nowMs)
    }

    private suspend fun <T> pullChangeReadableDelta(
        store: HealthDataStore,
        dataType: T,
        dataTypeKey: String,
        extPrefix: String,
        session: HealthMetricsCursorStore.SessionBinding,
        cursorState: HealthMetricsCursorStore.CursorState,
        nowInstant: Instant,
        nowMs: Long,
        nowLocal: LocalDateTime,
        mapper: (HealthDataPoint) -> JSONObject?,
    ): MetricDelta where T : DataType, T : DataType.ChangeReadable<HealthDataPoint> {
        val prevCursor = cursorState.metricCursorsUtcMs[dataTypeKey]
        val measurements = mutableListOf<JSONObject>()
        val deletedIds = linkedSetOf<String>()

        if (!HealthMetricsSyncConfig.isCursorExpiredOrMissing(prevCursor, nowMs)) {
            val ok = runCatching {
                readAllChanges(store, dataType, Instant.ofEpochMilli(prevCursor!!), nowInstant) { ch ->
                    when (ch.changeType) {
                        ChangeType.DELETE -> ch.deleteDataUid?.takeIf { it.isNotBlank() }?.let { deletedIds.add("$extPrefix$it") }
                        ChangeType.UPSERT -> (ch.upsertDataPoint as? HealthDataPoint)?.let { dp ->
                            mapper(dp)?.let { measurements.add(it) }
                        }
                    }
                }
            }.isSuccess
            if (ok) {
                return MetricDelta(dataTypeKey, measurements, deletedIds.toList(), nowMs)
            }
            measurements.clear()
            deletedIds.clear()
        }

        // Bootstrap or expired-cursor recovery: bounded 7-day readData (DualTimeBuilder)
        val startLocal = nowLocal.minusDays(HealthMetricsSyncConfig.BOOTSTRAP_LOOKBACK_DAYS)
        val readReq = when (dataType) {
            is DataType.SleepType -> dataType.readDataRequestBuilder
                .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal)).setOrdering(Ordering.DESC).setLimit(100).build()
            is DataType.FloorsClimbedType -> dataType.readDataRequestBuilder
                .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal)).setOrdering(Ordering.DESC).setLimit(200).build()
            is DataType.ExerciseType -> dataType.readDataRequestBuilder
                .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal)).setOrdering(Ordering.DESC).setLimit(100).build()
            is DataType.BodyCompositionType -> dataType.readDataRequestBuilder
                .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal)).setOrdering(Ordering.DESC).setLimit(100).build()
            is DataType.NutritionType -> dataType.readDataRequestBuilder
                .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal)).setOrdering(Ordering.DESC).setLimit(200).build()
            is DataType.WaterIntakeType -> dataType.readDataRequestBuilder
                .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal)).setOrdering(Ordering.DESC).setLimit(200).build()
            is DataType.SkinTemperatureType -> dataType.readDataRequestBuilder
                .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal)).setOrdering(Ordering.DESC).setLimit(100).build()
            is DataType.BodyTemperatureType -> dataType.readDataRequestBuilder
                .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal)).setOrdering(Ordering.DESC).setLimit(100).build()
            is DataType.BloodOxygenType -> dataType.readDataRequestBuilder
                .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal)).setOrdering(Ordering.DESC).setLimit(200).build()
            is DataType.BloodGlucoseType -> dataType.readDataRequestBuilder
                .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal)).setOrdering(Ordering.DESC).setLimit(200).build()
            else -> return MetricDelta(dataTypeKey, emptyList(), emptyList(), nowMs)
        }
        store.readData(readReq).dataList.forEach { dp ->
            mapper(dp)?.let { measurements.add(it) }
        }
        return MetricDelta(dataTypeKey, measurements, emptyList(), nowMs)
    }

    private suspend fun readAllChanges(
        store: HealthDataStore,
        dataType: DataType.ChangeReadable<HealthDataPoint>,
        since: Instant,
        until: Instant,
        onChange: (com.samsung.android.sdk.health.data.data.Change<HealthDataPoint>) -> Unit,
    ) {
        var pageToken: String? = null
        var pageGuard = 0
        do {
            pageGuard++
            val builder = dataType.changedDataRequestBuilder
                .setChangeTimeFilter(InstantTimeFilter.of(since, until))
                .setPageSize(100)
            if (!pageToken.isNullOrBlank()) builder.setPageToken(pageToken)
            val resp = store.readChanges(builder.build())
            resp.dataList.forEach(onChange)
            pageToken = resp.pageToken
        } while (!pageToken.isNullOrBlank() && pageGuard < 20)
    }

    // =========================================================================
    // Virtual Metric Shelf Mappers (preserving timestamps, units, provenance, missing vs 0)
    // =========================================================================

    private fun mapSleepPoint(session: HealthMetricsCursorStore.SessionBinding, dp: HealthDataPoint): JSONObject? {
        val endInst = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(endInst.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val duration = dp.getValue(DataType.SleepType.DURATION)
        val totalHours = when {
            duration != null && duration.seconds > 0 -> round2(duration.seconds / 3600.0)
            dp.endTime != null && dp.endTime!!.isAfter(dp.startTime) ->
                round2((dp.endTime!!.toEpochMilli() - dp.startTime.toEpochMilli()) / 3_600_000.0)
            else -> return null
        }
        if (totalHours <= 0.0 || totalHours > 24.0) return null

        var deepMs = 0L
        var remMs = 0L
        var lightMs = 0L
        var awakeMs = 0L
        var awakenings = 0
        var hasStages = false
        val sessions: List<SleepSession>? = dp.getValue(DataType.SleepType.SESSIONS)
        sessions?.forEach { s ->
            s.stages?.forEach { st ->
                hasStages = true
                val d = (st.endTime.toEpochMilli() - st.startTime.toEpochMilli()).coerceAtLeast(0L)
                when (st.stage) {
                    DataType.SleepType.StageType.DEEP -> deepMs += d
                    DataType.SleepType.StageType.REM -> remMs += d
                    DataType.SleepType.StageType.LIGHT -> lightMs += d
                    DataType.SleepType.StageType.AWAKE -> {
                        awakeMs += d
                        if (d > 0L) awakenings++
                    }
                    else -> Unit
                }
            }
        }
        val sleepScore = dp.getValue(DataType.SleepType.SLEEP_SCORE)
        val extId = "shds:sleep:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: endInst.toEpochMilli().toString()
        val meta = baseShelfMeta(session, dp, "sleep_session", "minutes", "session", extId, ver).apply {
            // Existing WAKE_UP sleep_end contract (Requirement #4)
            put("event", "sleep_end")
            put("status", "completed")
            put("is_complete", true)
            put("sleep_session_id", extId)
            put("sleep_start", dp.startTime.toString())
            put("sleep_end", endInst.toString())
            put("sleep_hours", totalHours)
            if (sleepScore != null) put("sleep_score", sleepScore)
            if (hasStages) {
                if (deepMs > 0L) put("deep_hours", round2(deepMs / 3_600_000.0))
                if (remMs > 0L) put("rem_hours", round2(remMs / 3_600_000.0))
                if (lightMs > 0L) put("light_hours", round2(lightMs / 3_600_000.0))
                if (awakeMs > 0L) put("awake_hours", round2(awakeMs / 3_600_000.0))
                put("awakenings_count", awakenings)
            }
        }
        return buildMeasurementEnvelope(session, endInst.toString(), "samsung_health_data_sdk_sleep", meta)
    }

    private fun mapEnergyScorePoint(session: HealthMetricsCursorStore.SessionBinding, dp: HealthDataPoint): JSONObject? {
        val score = dp.getValue(DataType.EnergyScoreType.ENERGY_SCORE)?.toDouble() ?: return null
        if (!score.isFinite() || score < 0.0 || score > 100.0) return null
        val ts = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(ts.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val extId = "shds:energy_score:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: ts.toEpochMilli().toString()
        val meta = baseShelfMeta(session, dp, "energy_score", "score_0_100", "daily_score", extId, ver).apply {
            put("energy_score", round1(score))
        }
        return buildMeasurementEnvelope(session, ts.toString(), "samsung_health_data_sdk_energy_score", meta)
    }

    private fun mapFloorsPoint(session: HealthMetricsCursorStore.SessionBinding, dp: HealthDataPoint): JSONObject? {
        val floors = dp.getValue(DataType.FloorsClimbedType.FLOOR)?.toDouble() ?: return null
        if (!floors.isFinite() || floors < 0.0 || floors > 5000.0) return null
        val ts = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(ts.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val extId = "shds:floors:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: ts.toEpochMilli().toString()
        val meta = baseShelfMeta(session, dp, "floors_climbed", "floors", "interval", extId, ver).apply {
            put("floors_climbed", round1(floors))
        }
        return buildMeasurementEnvelope(session, ts.toString(), "samsung_health_data_sdk_floors", meta)
    }

    private fun mapExercisePoint(session: HealthMetricsCursorStore.SessionBinding, dp: HealthDataPoint): JSONObject? {
        val endInst = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(endInst.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val sessions: List<ExerciseSession>? = dp.getValue(DataType.ExerciseType.SESSIONS)
        val firstSession = sessions?.firstOrNull()
        val durSec = firstSession?.duration?.seconds
            ?: ((endInst.toEpochMilli() - dp.startTime.toEpochMilli()) / 1000L).coerceAtLeast(0L)
        val durMin = (durSec / 60.0).roundToInt().coerceIn(1, 1440)
        val exType = (firstSession?.exerciseType ?: dp.getValue(DataType.ExerciseType.EXERCISE_TYPE))
            ?.name?.lowercase() ?: "workout"
        val extId = "shds:exercise:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: endInst.toEpochMilli().toString()
        val meta = baseShelfMeta(session, dp, "exercise_session", "minutes", "session", extId, ver).apply {
            put("workout_session_id", extId)
            put("activity_record_id", extId)
            put("workout_type", exType)
            put("workout_duration_minutes", durMin)
            put("activity_minutes", durMin)
            // GPS route strictly NEVER read or stored (Requirement #11)
            firstSession?.vo2Max?.toDouble()?.takeIf { it.isFinite() && it in 5.0..120.0 }?.let {
                put("vo2_max", round1(it))
            }
            firstSession?.meanHeartRate?.toDouble()?.takeIf { it.isFinite() && it in 20.0..300.0 }?.let {
                put("exercise_mean_hr_bpm", round1(it))
            }
            firstSession?.maxHeartRate?.toDouble()?.takeIf { it.isFinite() && it in 20.0..300.0 }?.let {
                put("exercise_max_hr_bpm", round1(it))
            }
            firstSession?.calories?.toDouble()?.takeIf { it.isFinite() && it in 0.0..25000.0 }?.let {
                put("exercise_calories_kcal", round1(it))
            }
            firstSession?.distance?.toDouble()?.takeIf { it.isFinite() && it in 0.0..500000.0 }?.let {
                put("exercise_distance_m", round1(it))
            }
        }
        return buildMeasurementEnvelope(session, endInst.toString(), "samsung_health_data_sdk_exercise", meta, phase = "workout")
    }

    private fun mapBodyCompositionPoint(session: HealthMetricsCursorStore.SessionBinding, dp: HealthDataPoint): JSONObject? {
        val ts = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(ts.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val bc = JSONObject()
        dp.getValue(DataType.BodyCompositionType.WEIGHT)?.toDouble()?.takeIf { it.isFinite() && it in 10.0..400.0 }?.let { bc.put("weight_kg", round2(it)) }
        dp.getValue(DataType.BodyCompositionType.HEIGHT)?.toDouble()?.takeIf { it.isFinite() && it in 40.0..280.0 }?.let { bc.put("height_cm", round1(it)) }
        dp.getValue(DataType.BodyCompositionType.BODY_FAT)?.toDouble()?.takeIf { it.isFinite() && it in 1.0..80.0 }?.let { bc.put("body_fat_pct", round1(it)) }
        dp.getValue(DataType.BodyCompositionType.SKELETAL_MUSCLE)?.toDouble()?.takeIf { it.isFinite() && it in 1.0..90.0 }?.let { bc.put("skeletal_muscle_pct", round1(it)) }
        dp.getValue(DataType.BodyCompositionType.MUSCLE_MASS)?.toDouble()?.takeIf { it.isFinite() && it in 1.0..90.0 }?.let { bc.put("muscle_mass_pct", round1(it)) }
        dp.getValue(DataType.BodyCompositionType.BASAL_METABOLIC_RATE)?.takeIf { it in 200..10000 }?.let { bc.put("basal_metabolic_rate_kcal", it) }
        dp.getValue(DataType.BodyCompositionType.BODY_FAT_MASS)?.toDouble()?.takeIf { it.isFinite() && it in 0.5..300.0 }?.let { bc.put("body_fat_mass_kg", round2(it)) }
        dp.getValue(DataType.BodyCompositionType.FAT_FREE_MASS)?.toDouble()?.takeIf { it.isFinite() && it in 5.0..300.0 }?.let { bc.put("fat_free_mass_kg", round2(it)) }
        dp.getValue(DataType.BodyCompositionType.FAT_FREE)?.toDouble()?.takeIf { it.isFinite() && it in 10.0..99.0 }?.let { bc.put("fat_free_pct", round1(it)) }
        dp.getValue(DataType.BodyCompositionType.SKELETAL_MUSCLE_MASS)?.toDouble()?.takeIf { it.isFinite() && it in 1.0..200.0 }?.let { bc.put("skeletal_muscle_mass_kg", round2(it)) }
        dp.getValue(DataType.BodyCompositionType.TOTAL_BODY_WATER)?.toDouble()?.takeIf { it.isFinite() && it in 5.0..150.0 }?.let { bc.put("total_body_water_l", round2(it)) }
        dp.getValue(DataType.BodyCompositionType.BODY_MASS_INDEX)?.toDouble()?.takeIf { it.isFinite() && it in 5.0..100.0 }?.let { bc.put("bmi", round1(it)) }
        if (bc.length() == 0) return null
        val extId = "shds:body_comp:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: ts.toEpochMilli().toString()
        val meta = baseShelfMeta(session, dp, "body_composition", "kg", "instantaneous", extId, ver).apply {
            put("body_composition", bc)
        }
        return buildMeasurementEnvelope(session, ts.toString(), "samsung_health_data_sdk_body_composition", meta)
    }

    private fun mapNutritionPoint(session: HealthMetricsCursorStore.SessionBinding, dp: HealthDataPoint): JSONObject? {
        val ts = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(ts.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val nut = JSONObject()
        fun addNum(field: com.samsung.android.sdk.health.data.data.Field<Float>, key: String, maxVal: Double) {
            dp.getValue(field)?.toDouble()?.takeIf { it.isFinite() && it in 0.0..maxVal }?.let { nut.put(key, round2(it)) }
        }
        addNum(DataType.NutritionType.CALORIES, "calories_kcal", 25000.0)
        addNum(DataType.NutritionType.TOTAL_FAT, "total_fat_g", 1000.0)
        addNum(DataType.NutritionType.SATURATED_FAT, "saturated_fat_g", 1000.0)
        addNum(DataType.NutritionType.POLYSATURATED_FAT, "polysaturated_fat_g", 1000.0)
        addNum(DataType.NutritionType.MONOSATURATED_FAT, "monosaturated_fat_g", 1000.0)
        addNum(DataType.NutritionType.TRANS_FAT, "trans_fat_g", 500.0)
        addNum(DataType.NutritionType.CARBOHYDRATE, "carbohydrate_g", 2000.0)
        addNum(DataType.NutritionType.DIETARY_FIBER, "dietary_fiber_g", 500.0)
        addNum(DataType.NutritionType.SUGAR, "sugar_g", 2000.0)
        addNum(DataType.NutritionType.PROTEIN, "protein_g", 1000.0)
        addNum(DataType.NutritionType.CHOLESTEROL, "cholesterol_mg", 10000.0)
        addNum(DataType.NutritionType.SODIUM, "sodium_mg", 50000.0)
        addNum(DataType.NutritionType.POTASSIUM, "potassium_mg", 50000.0)
        addNum(DataType.NutritionType.VITAMIN_A, "vitamin_a_pct", 10000.0)
        addNum(DataType.NutritionType.VITAMIN_C, "vitamin_c_pct", 10000.0)
        addNum(DataType.NutritionType.CALCIUM, "calcium_mg", 20000.0)
        addNum(DataType.NutritionType.IRON, "iron_mg", 1000.0)
        if (nut.length() == 0) return null
        dp.getValue(DataType.NutritionType.MEAL_TYPE)?.let { nut.put("meal_type", it.name.lowercase()) }
        val extId = "shds:nutrition:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: ts.toEpochMilli().toString()
        val meta = baseShelfMeta(session, dp, "nutrition_intake", "kcal", "session", extId, ver).apply {
            put("nutrition", nut)
        }
        return buildMeasurementEnvelope(session, ts.toString(), "samsung_health_data_sdk_nutrition", meta)
    }

    private fun mapWaterPoint(session: HealthMetricsCursorStore.SessionBinding, dp: HealthDataPoint): JSONObject? {
        val ml = dp.getValue(DataType.WaterIntakeType.AMOUNT)?.toDouble() ?: return null
        if (!ml.isFinite() || ml < 0.0 || ml > 20000.0) return null
        val ts = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(ts.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val extId = "shds:water:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: ts.toEpochMilli().toString()
        val meta = baseShelfMeta(session, dp, "water_intake", "ml", "interval", extId, ver).apply {
            put("water_intake_ml", round1(ml))
        }
        return buildMeasurementEnvelope(session, ts.toString(), "samsung_health_data_sdk_water", meta)
    }

    private fun mapSkinTempPoint(
        session: HealthMetricsCursorStore.SessionBinding,
        dp: HealthDataPoint,
        associatedSleepUid: String? = null,
    ): JSONObject? {
        val tempC = dp.getValue(DataType.SkinTemperatureType.SKIN_TEMPERATURE)?.toDouble() ?: return null
        if (!tempC.isFinite() || tempC < 25.0 || tempC > 45.0) return null
        val ts = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(ts.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val extId = "shds:skin_temp:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: ts.toEpochMilli().toString()
        val minT = dp.getValue(DataType.SkinTemperatureType.MIN_SKIN_TEMPERATURE)?.toDouble()
        val maxT = dp.getValue(DataType.SkinTemperatureType.MAX_SKIN_TEMPERATURE)?.toDouble()
        val series: List<SkinTemperature>? = dp.getValue(DataType.SkinTemperatureType.SERIES_DATA)
        val meta = baseShelfMeta(session, dp, "skin_temperature", "celsius", "interval", extId, ver).apply {
            put("skin_temperature_c", round2(tempC))
            if (minT != null && minT.isFinite() && minT in 25.0..45.0) put("skin_temperature_min_c", round2(minT))
            if (maxT != null && maxT.isFinite() && maxT in 25.0..45.0) put("skin_temperature_max_c", round2(maxT))
            if (!series.isNullOrEmpty()) put("series_sample_count", series.size)
            if (!associatedSleepUid.isNullOrBlank()) put("associated_sleep_uid", "shds:sleep:$associatedSleepUid")
        }
        return buildMeasurementEnvelope(session, ts.toString(), "samsung_health_data_sdk_skin_temp", meta)
    }

    private fun mapBodyTempPoint(session: HealthMetricsCursorStore.SessionBinding, dp: HealthDataPoint): JSONObject? {
        val tempC = dp.getValue(DataType.BodyTemperatureType.BODY_TEMPERATURE)?.toDouble() ?: return null
        if (!tempC.isFinite() || tempC < 30.0 || tempC > 45.0) return null
        val ts = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(ts.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val extId = "shds:body_temp:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: ts.toEpochMilli().toString()
        val meta = baseShelfMeta(session, dp, "body_temperature", "celsius", "instantaneous", extId, ver).apply {
            put("body_temperature_c", round2(tempC))
        }
        return buildMeasurementEnvelope(session, ts.toString(), "samsung_health_data_sdk_body_temp", meta)
    }

    private fun mapBloodOxygenPoint(
        session: HealthMetricsCursorStore.SessionBinding,
        dp: HealthDataPoint,
        associatedSleepUid: String? = null,
    ): JSONObject? {
        val pct = dp.getValue(DataType.BloodOxygenType.OXYGEN_SATURATION)?.toDouble()?.roundToInt() ?: return null
        if (pct !in 50..100) return null
        val ts = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(ts.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val extId = "shds:spo2:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: ts.toEpochMilli().toString()
        val minSp = dp.getValue(DataType.BloodOxygenType.MIN_OXYGEN_SATURATION)?.toDouble()?.roundToInt()
        val maxSp = dp.getValue(DataType.BloodOxygenType.MAX_OXYGEN_SATURATION)?.toDouble()?.roundToInt()
        val series: List<OxygenSaturation>? = dp.getValue(DataType.BloodOxygenType.SERIES_DATA)
        val meta = baseShelfMeta(session, dp, "nocturnal_spo2", "percent", "interval", extId, ver).apply {
            if (minSp != null && minSp in 50..100) put("spo2_min", minSp)
            if (maxSp != null && maxSp in 50..100) put("spo2_max", maxSp)
            if (!series.isNullOrEmpty()) put("series_sample_count", series.size)
            if (!associatedSleepUid.isNullOrBlank()) put("associated_sleep_uid", "shds:sleep:$associatedSleepUid")
            // Owner Decision #4: accumulated/nocturnal SpO2 NEVER substitutes live Mode 2 SPO2_ON_DEMAND
            put("substitutes_mode2_live_spo2", false)
        }
        return buildMeasurementEnvelope(
            session = session,
            measuredAtIso = ts.toString(),
            note = "samsung_health_data_sdk_spo2",
            rawMetadata = meta,
            spo2 = pct,
            phase = if (!associatedSleepUid.isNullOrBlank()) "sleep" else "standby",
        )
    }

    private fun mapBloodGlucosePoint(session: HealthMetricsCursorStore.SessionBinding, dp: HealthDataPoint): JSONObject? {
        val mmol = dp.getValue(DataType.BloodGlucoseType.GLUCOSE_LEVEL)?.toDouble() ?: return null
        if (!mmol.isFinite() || mmol < 0.5 || mmol > 50.0) return null
        val ts = dp.endTime ?: dp.startTime
        if (!HealthMetricsSyncConfig.passesCycleFloor(ts.toEpochMilli(), session.cycleFloorUtcMs)) return null
        val extId = "shds:glucose:${dp.uid}"
        val ver = dp.updateTime?.toEpochMilli()?.toString() ?: ts.toEpochMilli().toString()
        val meta = baseShelfMeta(session, dp, "blood_glucose", "mmol_l", "instantaneous", extId, ver).apply {
            put("blood_glucose_mmol_l", round2(mmol))
            dp.getValue(DataType.BloodGlucoseType.MEAL_STATUS)?.let { put("meal_status", it.name.lowercase()) }
            dp.getValue(DataType.BloodGlucoseType.MEASUREMENT_TYPE)?.let { put("measurement_type", it.name.lowercase()) }
            dp.getValue(DataType.BloodGlucoseType.SAMPLE_SOURCE_TYPE)?.let { put("sample_source_type", it.name.lowercase()) }
        }
        return buildMeasurementEnvelope(session, ts.toString(), "samsung_health_data_sdk_blood_glucose", meta)
    }

    private fun baseShelfMeta(
        session: HealthMetricsCursorStore.SessionBinding,
        dp: HealthDataPoint,
        canonicalMetric: String,
        unit: String,
        aggregationSemantics: String,
        extId: String,
        versionToken: String,
    ): JSONObject = JSONObject().apply {
        put("canonical_metric", canonicalMetric)
        put("unit", unit)
        put("aggregation_semantics", aggregationSemantics)
        put("window_start", dp.startTime.toString())
        dp.endTime?.let { put("window_end", it.toString()) }
        dp.zoneOffset?.id?.let { put("zone_offset", it) }
        dp.updateTime?.let { put("source_update_time", it.toString()) }
        put("external_record_id", extId)
        put("idempotency_key", HealthMetricsSyncConfig.buildIdempotencyKey(session.cycleId, extId, versionToken))
        put("transport_origin", HealthMetricsSyncConfig.TRANSPORT_ORIGIN_DATA_SDK)
        put("data_source", dp.dataSource?.appId ?: HealthMetricsSyncConfig.SAMSUNG_HEALTH_PACKAGE)
        put("replace_by_external_record_id", true)
    }

    private fun buildMeasurementEnvelope(
        session: HealthMetricsCursorStore.SessionBinding,
        measuredAtIso: String,
        note: String,
        rawMetadata: JSONObject,
        spo2: Int? = null,
        phase: String = "standby",
    ): JSONObject = JSONObject().apply {
        put("cycle_id", session.cycleId)
        put("measured_at", measuredAtIso)
        put("source", "watch_sensor")
        if (spo2 != null) put("spo2", spo2)
        put("is_simulated", false)
        put("is_historical", false)
        put("ingestion_mode", "sync_backfill")
        put("phase", phase)
        put("note", note)
        rawMetadata.put("ingestion_mode", "sync_backfill")
        put("raw_metadata", rawMetadata)
    }

    private fun querySamsungHealthVersion(context: Context): String? = try {
        val pm = context.applicationContext.packageManager
        val info = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            pm.getPackageInfo(
                HealthMetricsSyncConfig.SAMSUNG_HEALTH_PACKAGE,
                PackageManager.PackageInfoFlags.of(0),
            )
        } else {
            @Suppress("DEPRECATION")
            pm.getPackageInfo(HealthMetricsSyncConfig.SAMSUNG_HEALTH_PACKAGE, 0)
        }
        info.versionName
    } catch (_: Exception) {
        null
    }

    private fun round1(v: Double): Double = round(v * 10.0) / 10.0
    private fun round2(v: Double): Double = round(v * 100.0) / 100.0
}
