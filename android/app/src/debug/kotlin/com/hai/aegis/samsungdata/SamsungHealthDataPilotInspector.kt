package com.hai.aegis.samsungdata

import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.os.PowerManager
import android.util.Log
import com.samsung.android.sdk.health.data.HealthDataService
import com.samsung.android.sdk.health.data.HealthDataStore
import com.samsung.android.sdk.health.data.data.ChangeType
import com.samsung.android.sdk.health.data.data.HealthDataPoint
import com.samsung.android.sdk.health.data.data.entries.BloodGlucose
import com.samsung.android.sdk.health.data.data.entries.ExerciseSession
import com.samsung.android.sdk.health.data.data.entries.OxygenSaturation
import com.samsung.android.sdk.health.data.data.entries.SkinTemperature
import com.samsung.android.sdk.health.data.data.entries.SleepSession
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
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.time.Duration
import java.time.Instant
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.ZoneId
import java.time.temporal.ChronoUnit

/**
 * HR-04 Phase 2 — Strictly Debug-Only, Strictly Read-Only Samsung Health Data SDK 1.1.0 Inspector.
 *
 * - Never writes to or modifies Samsung Health.
 * - Never sends anything to production Backend or touches VitalsSyncQueue / HealthConnect / Wear.
 * - Never accesses protected Backend DBs.
 * - Writes redacted structural summaries ONLY to app-private `filesDir/hr04_pilot/`.
 */
object SamsungHealthDataPilotInspector {
    private const val TAG = "AegisHr04DataPilot"
    private const val REPORT_DIR = "hr04_pilot"
    const val FOREGROUND_REPORT_FILE = "latest_diagnostic_report.json"
    const val BACKGROUND_REPORT_FILE = "latest_background_report.json"

    data class EnvironmentCheckResult(
        val androidSdkInt: Int,
        val apiSupported: Boolean,
        val samsungHealthInstalled: Boolean,
        val samsungHealthVersionName: String?,
        val samsungHealthVersionSupported: Boolean,
        val grantedKeys: Set<String>,
        val deniedOrUnrequestedKeys: Set<String>,
        val error: SamsungHealthDataPilotSdkRegistry.ClassifiedSdkError?,
    ) {
        fun toJson(): JSONObject = JSONObject().apply {
            put("android_sdk_int", androidSdkInt)
            put("api_supported", apiSupported)
            put("samsung_health_installed", samsungHealthInstalled)
            put("samsung_health_version_name", samsungHealthVersionName ?: JSONObject.NULL)
            put("samsung_health_version_supported", samsungHealthVersionSupported)
            put("min_samsung_health_version", SamsungHealthDataPilotConfig.MIN_SAMSUNG_HEALTH_VERSION)
            put("sdk_version_expected", SamsungHealthDataPilotConfig.SDK_VERSION_EXPECTED)
            put("granted_count", grantedKeys.size)
            put("total_requested_types", SamsungHealthDataPilotConfig.ALLOWED_SHELVES.size)
            put("granted_keys", JSONArray(grantedKeys.toList()))
            put("missing_permission_keys", JSONArray(deniedOrUnrequestedKeys.toList()))
            if (error != null) {
                put("error", JSONObject().apply {
                    put("status", error.status.name)
                    put("class", error.errorClass)
                    put("code", error.errorCode ?: JSONObject.NULL)
                    put("code_name", error.errorCodeName)
                    put("message", error.message)
                    put("has_resolution", error.hasResolution)
                })
            }
        }
    }

    suspend fun checkEnvironment(context: Context): EnvironmentCheckResult {
        val sdkInt = Build.VERSION.SDK_INT
        val apiSupported = sdkInt >= SamsungHealthDataPilotConfig.MIN_ANDROID_SDK_INT
        val shealthVersion = querySamsungHealthVersion(context)
        val installed = shealthVersion != null
        val versionSupported = SamsungHealthDataPilotConfig.isVersionAtLeast(shealthVersion)

        if (!apiSupported || !installed || !versionSupported) {
            return EnvironmentCheckResult(
                androidSdkInt = sdkInt,
                apiSupported = apiSupported,
                samsungHealthInstalled = installed,
                samsungHealthVersionName = shealthVersion,
                samsungHealthVersionSupported = versionSupported,
                grantedKeys = emptySet(),
                deniedOrUnrequestedKeys = SamsungHealthDataPilotConfig.ALLOWED_DATA_TYPE_KEYS,
                error = null,
            )
        }

        return try {
            val store = HealthDataService.getStore(context.applicationContext)
            val requested = SamsungHealthDataPilotSdkRegistry.buildReadOnlyPermissions()
            val granted: Set<Permission> = store.getGrantedPermissions(requested)
            val grantedKeys = linkedSetOf<String>()
            for ((key, dt) in SamsungHealthDataPilotSdkRegistry.ALLOWED_DATA_TYPES) {
                if (granted.any { it.dataType == dt }) {
                    grantedKeys.add(key)
                }
            }
            val missingKeys = SamsungHealthDataPilotConfig.ALLOWED_DATA_TYPE_KEYS - grantedKeys
            EnvironmentCheckResult(
                androidSdkInt = sdkInt,
                apiSupported = true,
                samsungHealthInstalled = true,
                samsungHealthVersionName = shealthVersion,
                samsungHealthVersionSupported = true,
                grantedKeys = grantedKeys,
                deniedOrUnrequestedKeys = missingKeys,
                error = null,
            )
        } catch (t: Throwable) {
            val classified = SamsungHealthDataPilotSdkRegistry.classifyException(t)
            EnvironmentCheckResult(
                androidSdkInt = sdkInt,
                apiSupported = true,
                samsungHealthInstalled = true,
                samsungHealthVersionName = shealthVersion,
                samsungHealthVersionSupported = true,
                grantedKeys = emptySet(),
                deniedOrUnrequestedKeys = SamsungHealthDataPilotConfig.ALLOWED_DATA_TYPE_KEYS,
                error = classified,
            )
        }
    }

    suspend fun runDiagnosticSnapshot(
        context: Context,
        lookbackDays: Int = SamsungHealthDataPilotConfig.DEFAULT_LOOKBACK_DAYS,
        triggerMode: String = "foreground",
        outputFileName: String = FOREGROUND_REPORT_FILE,
    ): JSONObject {
        val startedAtUtc = Instant.now()
        val pm = context.applicationContext.getSystemService(Context.POWER_SERVICE) as? PowerManager
        val screenInteractiveAtRun = pm?.isInteractive
        val env = checkEnvironment(context)

        val root = JSONObject().apply {
            put("pilot_id", "hr04_phase2_samsung_health_data_sdk_1_1_0")
            put("read_only_enforced", true)
            put("trigger_mode", triggerMode)
            put("lookback_days", lookbackDays)
            put("started_at_utc", startedAtUtc.toString())
            put("device_timezone", ZoneId.systemDefault().id)
            put("screen_interactive_at_run", screenInteractiveAtRun ?: JSONObject.NULL)
            put("environment", env.toJson())
            put("denied_data_types_never_requested", JSONArray(SamsungHealthDataPilotConfig.DENIED_DATA_TYPE_KEYS.toList()))
        }

        val shelvesArray = JSONArray()
        val statusCounts = linkedMapOf(
            "OK" to 0,
            "EMPTY" to 0,
            "PERMISSION_DENIED" to 0,
            "UNSUPPORTED" to 0,
            "ERROR" to 0,
        )

        val canQueryStore = env.apiSupported &&
            env.samsungHealthInstalled &&
            env.samsungHealthVersionSupported &&
            env.error == null

        val store: HealthDataStore? = if (canQueryStore) {
            runCatching { HealthDataService.getStore(context.applicationContext) }.getOrNull()
        } else {
            null
        }

        val nowInstant = Instant.now()
        val nowLocal = LocalDateTime.now()
        val startLocal = nowLocal.minusDays(lookbackDays.toLong())
        val startDate = LocalDate.now().minusDays(lookbackDays.toLong())
        val endDate = LocalDate.now().plusDays(1) // exclusive upper bound to include today
        val changeStartInstant = nowInstant.minus(lookbackDays.toLong(), ChronoUnit.DAYS)

        for (spec in SamsungHealthDataPilotConfig.ALLOWED_SHELVES) {
            val shelfJson = when {
                !env.apiSupported || !env.samsungHealthInstalled || !env.samsungHealthVersionSupported -> {
                    buildStatusOnlyShelf(
                        spec = spec,
                        status = SamsungHealthDataPilotConfig.MetricDiagnosticStatus.UNSUPPORTED,
                        reason = "platform_unavailable_or_old_version",
                    )
                }
                env.error != null -> {
                    buildStatusOnlyShelf(
                        spec = spec,
                        status = env.error.status,
                        reason = "${env.error.errorCodeName}: ${env.error.message}",
                        errorObj = env.error,
                    )
                }
                store == null -> {
                    buildStatusOnlyShelf(
                        spec = spec,
                        status = SamsungHealthDataPilotConfig.MetricDiagnosticStatus.ERROR,
                        reason = "store_unavailable",
                    )
                }
                spec.dataTypeKey !in env.grantedKeys -> {
                    buildStatusOnlyShelf(
                        spec = spec,
                        status = SamsungHealthDataPilotConfig.MetricDiagnosticStatus.PERMISSION_DENIED,
                        reason = "read_permission_not_granted",
                    )
                }
                else -> {
                    inspectSingleShelf(
                        store = store,
                        spec = spec,
                        startLocal = startLocal,
                        nowLocal = nowLocal,
                        startDate = startDate,
                        endDate = endDate,
                        changeStartInstant = changeStartInstant,
                        nowInstant = nowInstant,
                    )
                }
            }

            val st = shelfJson.optString("status", "ERROR")
            statusCounts[st] = (statusCounts[st] ?: 0) + 1
            shelvesArray.put(shelfJson)
        }

        root.put("finished_at_utc", Instant.now().toString())
        root.put("duration_ms", Duration.between(startedAtUtc, Instant.now()).toMillis())
        root.put("status_summary", JSONObject().apply {
            statusCounts.forEach { (k, v) -> put(k, v) }
        })
        root.put("virtual_metric_shelves", shelvesArray)

        val savedFile = persistPrivateReport(context, outputFileName, root.toString(2))
        root.put("private_report_path", savedFile.absolutePath)

        // Logcat prints ONLY non-PHI status counts & path
        Log.i(
            TAG,
            "HR04_PILOT_DONE trigger=$triggerMode interactive=$screenInteractiveAtRun " +
                "granted=${env.grantedKeys.size}/${SamsungHealthDataPilotConfig.ALLOWED_SHELVES.size} " +
                "summary=$statusCounts path=${savedFile.absolutePath}",
        )
        return root
    }

    private suspend fun inspectSingleShelf(
        store: HealthDataStore,
        spec: SamsungHealthDataPilotConfig.VirtualMetricShelfSpec,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        startDate: LocalDate,
        endDate: LocalDate,
        changeStartInstant: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val shelf = baseShelfJson(spec)
        return try {
            when (spec.dataTypeKey) {
                "SLEEP" -> inspectSleep(store, shelf, startLocal, nowLocal, changeStartInstant, nowInstant)
                "ENERGY_SCORE" -> inspectEnergyScore(store, shelf, startDate, endDate, changeStartInstant, nowInstant)
                "STEPS" -> inspectSteps(store, shelf, startLocal, nowLocal)
                "ACTIVITY_SUMMARY" -> inspectActivitySummary(store, shelf, startLocal, nowLocal)
                "FLOORS_CLIMBED" -> inspectFloorsClimbed(store, shelf, startLocal, nowLocal, changeStartInstant, nowInstant)
                "EXERCISE" -> inspectExercise(store, shelf, startLocal, nowLocal, changeStartInstant, nowInstant)
                "BODY_COMPOSITION" -> inspectBodyComposition(store, shelf, startLocal, nowLocal, changeStartInstant, nowInstant)
                "NUTRITION" -> inspectNutrition(store, shelf, startLocal, nowLocal, changeStartInstant, nowInstant)
                "WATER_INTAKE" -> inspectWaterIntake(store, shelf, startLocal, nowLocal, changeStartInstant, nowInstant)
                "SKIN_TEMPERATURE" -> inspectSkinTemperature(store, shelf, startLocal, nowLocal, changeStartInstant, nowInstant)
                "BODY_TEMPERATURE" -> inspectBodyTemperature(store, shelf, startLocal, nowLocal, changeStartInstant, nowInstant)
                "BLOOD_OXYGEN" -> inspectBloodOxygen(store, shelf, startLocal, nowLocal, changeStartInstant, nowInstant)
                "BLOOD_GLUCOSE" -> inspectBloodGlucose(store, shelf, startLocal, nowLocal, changeStartInstant, nowInstant)
                else -> shelf.apply {
                    put("status", SamsungHealthDataPilotConfig.MetricDiagnosticStatus.UNSUPPORTED.name)
                }
            }
        } catch (t: Throwable) {
            val classified = SamsungHealthDataPilotSdkRegistry.classifyException(t)
            shelf.apply {
                put("status", classified.status.name)
                put("error", JSONObject().apply {
                    put("class", classified.errorClass)
                    put("code", classified.errorCode ?: JSONObject.NULL)
                    put("code_name", classified.errorCodeName)
                    put("message", classified.message)
                    put("has_resolution", classified.hasResolution)
                })
            }
        }
    }

    private suspend fun inspectSleep(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.SLEEP.readDataRequestBuilder
            .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal))
            .setOrdering(Ordering.DESC)
            .setLimit(50)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        val stageCounts = linkedMapOf<String, Int>()
        val sleepUids = mutableListOf<String>()

        for (dp in points) {
            sleepUids.add(dp.uid)
            if (dp.getValue(DataType.SleepType.DURATION) != null) inc(fieldHits, "DURATION")
            if (dp.getValue(DataType.SleepType.SLEEP_SCORE) != null) inc(fieldHits, "SLEEP_SCORE")
            val sessions: List<SleepSession>? = dp.getValue(DataType.SleepType.SESSIONS)
            if (!sessions.isNullOrEmpty()) {
                inc(fieldHits, "SESSIONS")
                for (s in sessions) {
                    s.stages?.forEach { st ->
                        inc(stageCounts, st.stage.name)
                    }
                }
            }
        }

        // Check associated BLOOD_OXYGEN and SKIN_TEMPERATURE for up to 3 most recent sleep records
        val assocSummary = JSONObject()
        var assocSpO2Total = 0
        var assocSkinTempTotal = 0
        var assocError: String? = null
        if (sleepUids.isNotEmpty()) {
            try {
                val idBuilder = IdFilter.builder()
                sleepUids.take(3).forEach { idBuilder.addDataUid(it) }
                val assocReq = DataTypes.SLEEP.associatedReadRequestBuilder
                    .setIdFilter(idBuilder.build())
                    .addAssociatedDataType(DataType.SleepType.Associates.BLOOD_OXYGEN)
                    .addAssociatedDataType(DataType.SleepType.Associates.SKIN_TEMPERATURE)
                    .build()
                val assocList = store.readAssociatedData(assocReq).dataList
                for (adp in assocList) {
                    assocSpO2Total += adp.getDataPointOf(DataTypes.BLOOD_OXYGEN)?.size ?: 0
                    assocSkinTempTotal += adp.getDataPointOf(DataTypes.SKIN_TEMPERATURE)?.size ?: 0
                }
            } catch (t: Throwable) {
                val c = SamsungHealthDataPilotSdkRegistry.classifyException(t)
                assocError = "${c.errorCodeName}: ${c.message}"
            }
        }
        assocSummary.put("checked_sleep_records", minOf(sleepUids.size, 3))
        assocSummary.put("associated_blood_oxygen_points", assocSpO2Total)
        assocSummary.put("associated_skin_temperature_points", assocSkinTempTotal)
        if (assocError != null) assocSummary.put("associated_error", assocError)

        val changesSummary = safeReadChanges(store, DataTypes.SLEEP, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary).apply {
            put("sleep_stage_counts", mapToJson(stageCounts))
            put("associated_data", assocSummary)
        }
    }

    private suspend fun inspectEnergyScore(
        store: HealthDataStore,
        shelf: JSONObject,
        startDate: LocalDate,
        endDate: LocalDate,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.ENERGY_SCORE.readDataRequestBuilder
            .setLocalDateFilter(LocalDateFilter.of(startDate, endDate))
            .setOrdering(Ordering.DESC)
            .setLimit(30)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        for (dp in points) {
            if (dp.getValue(DataType.EnergyScoreType.ENERGY_SCORE) != null) inc(fieldHits, "ENERGY_SCORE")
        }
        val changesSummary = safeReadChanges(store, DataTypes.ENERGY_SCORE, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary)
    }

    private suspend fun inspectSteps(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
    ): JSONObject {
        val hourlyStart = nowLocal.minusHours(48).truncatedTo(ChronoUnit.HOURS)
        val dailyStart = startLocal.toLocalDate().atStartOfDay()

        val hourlyReq = DataType.StepsType.TOTAL.requestBuilder
            .setLocalTimeFilterWithGroup(
                LocalTimeFilter.of(hourlyStart, nowLocal),
                LocalTimeGroup.of(LocalTimeGroupUnit.HOURLY, 1),
            )
            .build()
        val dailyReq = DataType.StepsType.TOTAL.requestBuilder
            .setLocalTimeFilterWithGroup(
                LocalTimeFilter.of(dailyStart, nowLocal),
                LocalTimeGroup.of(LocalTimeGroupUnit.DAILY, 1),
            )
            .build()

        val hourlyData = store.aggregateData(hourlyReq).dataList
        val dailyData = store.aggregateData(dailyReq).dataList
        val nonZeroHourly = hourlyData.count { (it.value ?: 0L) > 0L }
        val nonZeroDaily = dailyData.count { (it.value ?: 0L) > 0L }
        val totalRecords = hourlyData.size + dailyData.size
        val status = SamsungHealthDataPilotConfig.classifyMetricStatus(
            supported = true,
            permissionGranted = true,
            hasError = false,
            recordCount = if (nonZeroDaily > 0 || nonZeroHourly > 0 || totalRecords > 0) totalRecords else 0,
        )

        return shelf.apply {
            put("status", status.name)
            put("record_count", dailyData.size)
            put("hourly_bucket_count_48h", hourlyData.size)
            put("hourly_non_zero_buckets_48h", nonZeroHourly)
            put("daily_bucket_count_7d", dailyData.size)
            put("daily_non_zero_buckets_7d", nonZeroDaily)
            put("hourly_sum_today", sumLongToday(hourlyData.map { it.getStartLocalDateTime() to (it.value ?: 0L) }))
            put("daily_total_today", findLongToday(dailyData.map { it.getStartLocalDateTime() to (it.value ?: 0L) }) ?: JSONObject.NULL)
            put("read_changes_supported", false)
        }
    }

    private suspend fun inspectActivitySummary(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
    ): JSONObject {
        val hourlyStart = nowLocal.minusHours(48).truncatedTo(ChronoUnit.HOURS)
        val dailyStart = startLocal.toLocalDate().atStartOfDay()
        val hourlyFilter = LocalTimeFilter.of(hourlyStart, nowLocal)
        val dailyFilter = LocalTimeFilter.of(dailyStart, nowLocal)
        val hourlyGroup = LocalTimeGroup.of(LocalTimeGroupUnit.HOURLY, 1)
        val dailyGroup = LocalTimeGroup.of(LocalTimeGroupUnit.DAILY, 1)

        val opsJson = JSONObject()
        var totalBuckets = 0

        val activeCalH = store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_ACTIVE_CALORIES_BURNED.requestBuilder
                .setLocalTimeFilterWithGroup(hourlyFilter, hourlyGroup).build(),
        ).dataList
        val activeCalD = store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_ACTIVE_CALORIES_BURNED.requestBuilder
                .setLocalTimeFilterWithGroup(dailyFilter, dailyGroup).build(),
        ).dataList
        totalBuckets += activeCalD.size
        opsJson.put("TOTAL_ACTIVE_CALORIES_BURNED", JSONObject().apply {
            put("hourly_buckets_48h", activeCalH.size)
            put("daily_buckets_7d", activeCalD.size)
            put("daily_non_zero_7d", activeCalD.count { (it.value ?: 0f) > 0f })
            put("hourly_sum_today", sumFloatToday(activeCalH.map { it.getStartLocalDateTime() to (it.value ?: 0f) }))
            put("daily_total_today", findFloatToday(activeCalD.map { it.getStartLocalDateTime() to (it.value ?: 0f) }) ?: JSONObject.NULL)
        })

        val totalCalH = store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_CALORIES_BURNED.requestBuilder
                .setLocalTimeFilterWithGroup(hourlyFilter, hourlyGroup).build(),
        ).dataList
        val totalCalD = store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_CALORIES_BURNED.requestBuilder
                .setLocalTimeFilterWithGroup(dailyFilter, dailyGroup).build(),
        ).dataList
        totalBuckets += totalCalD.size
        opsJson.put("TOTAL_CALORIES_BURNED", JSONObject().apply {
            put("hourly_buckets_48h", totalCalH.size)
            put("daily_buckets_7d", totalCalD.size)
            put("daily_non_zero_7d", totalCalD.count { (it.value ?: 0f) > 0f })
            put("hourly_sum_today", sumFloatToday(totalCalH.map { it.getStartLocalDateTime() to (it.value ?: 0f) }))
            put("daily_total_today", findFloatToday(totalCalD.map { it.getStartLocalDateTime() to (it.value ?: 0f) }) ?: JSONObject.NULL)
        })

        val distH = store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_DISTANCE.requestBuilder
                .setLocalTimeFilterWithGroup(hourlyFilter, hourlyGroup).build(),
        ).dataList
        val distD = store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_DISTANCE.requestBuilder
                .setLocalTimeFilterWithGroup(dailyFilter, dailyGroup).build(),
        ).dataList
        totalBuckets += distD.size
        opsJson.put("TOTAL_DISTANCE", JSONObject().apply {
            put("hourly_buckets_48h", distH.size)
            put("daily_buckets_7d", distD.size)
            put("daily_non_zero_7d", distD.count { (it.value ?: 0f) > 0f })
        })

        val timeH = store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_ACTIVE_TIME.requestBuilder
                .setLocalTimeFilterWithGroup(hourlyFilter, hourlyGroup).build(),
        ).dataList
        val timeD = store.aggregateData(
            DataType.ActivitySummaryType.TOTAL_ACTIVE_TIME.requestBuilder
                .setLocalTimeFilterWithGroup(dailyFilter, dailyGroup).build(),
        ).dataList
        totalBuckets += timeD.size
        opsJson.put("TOTAL_ACTIVE_TIME", JSONObject().apply {
            put("hourly_buckets_48h", timeH.size)
            put("daily_buckets_7d", timeD.size)
            put("daily_non_zero_7d", timeD.count { (it.value?.seconds ?: 0L) > 0L })
        })

        val status = SamsungHealthDataPilotConfig.classifyMetricStatus(
            supported = true,
            permissionGranted = true,
            hasError = false,
            recordCount = totalBuckets,
        )
        return shelf.apply {
            put("status", status.name)
            put("record_count", totalBuckets)
            put("aggregate_operations_result", opsJson)
            put("read_changes_supported", false)
        }
    }

    private suspend fun inspectFloorsClimbed(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.FLOORS_CLIMBED.readDataRequestBuilder
            .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal))
            .setOrdering(Ordering.DESC)
            .setLimit(200)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        for (dp in points) {
            if (dp.getValue(DataType.FloorsClimbedType.FLOOR) != null) inc(fieldHits, "FLOOR")
        }
        val dailyAgg = runCatching {
            store.aggregateData(
                DataType.FloorsClimbedType.TOTAL.requestBuilder
                    .setLocalTimeFilterWithGroup(
                        LocalTimeFilter.of(startLocal.toLocalDate().atStartOfDay(), nowLocal),
                        LocalTimeGroup.of(LocalTimeGroupUnit.DAILY, 1),
                    )
                    .build(),
            ).dataList.size
        }.getOrNull()
        val changesSummary = safeReadChanges(store, DataTypes.FLOORS_CLIMBED, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary).apply {
            put("daily_aggregate_buckets_7d", dailyAgg ?: JSONObject.NULL)
        }
    }

    private suspend fun inspectExercise(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.EXERCISE.readDataRequestBuilder
            .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal))
            .setOrdering(Ordering.DESC)
            .setLimit(50)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        val sessionFieldHits = linkedMapOf<String, Int>()
        val exerciseTypesSeen = linkedSetOf<String>()

        for (dp in points) {
            val topType = dp.getValue(DataType.ExerciseType.EXERCISE_TYPE)
            if (topType != null) {
                inc(fieldHits, "EXERCISE_TYPE")
                exerciseTypesSeen.add(topType.name)
            }
            val title = dp.getValue(DataType.ExerciseType.CUSTOM_TITLE)
            if (!title.isNullOrBlank()) inc(fieldHits, "CUSTOM_TITLE_PRESENT_REDACTED")
            val sessions: List<ExerciseSession>? = dp.getValue(DataType.ExerciseType.SESSIONS)
            if (!sessions.isNullOrEmpty()) {
                inc(fieldHits, "SESSIONS")
                for (s in sessions) {
                    exerciseTypesSeen.add(s.exerciseType.name)
                    if (s.distance != null) inc(sessionFieldHits, "distance")
                    if (s.calories > 0f) inc(sessionFieldHits, "calories")
                    if (s.meanHeartRate != null) inc(sessionFieldHits, "meanHeartRate")
                    if (s.maxHeartRate != null) inc(sessionFieldHits, "maxHeartRate")
                    if (s.minHeartRate != null) inc(sessionFieldHits, "minHeartRate")
                    if (s.meanSpeed != null) inc(sessionFieldHits, "meanSpeed")
                    if (s.maxSpeed != null) inc(sessionFieldHits, "maxSpeed")
                    if (s.meanCadence != null) inc(sessionFieldHits, "meanCadence")
                    if (s.altitudeGain != null) inc(sessionFieldHits, "altitudeGain")
                    if (s.vo2Max != null) inc(sessionFieldHits, "vo2Max")
                    if (s.autoDetected != null) inc(sessionFieldHits, "autoDetected")
                    if (!s.log.isNullOrEmpty()) inc(sessionFieldHits, "log_series")
                    if (s.swimmingLog != null) inc(sessionFieldHits, "swimmingLog")
                    // GPS route strictly NOT accessed/collected (Requirement #11)
                }
            }
        }
        val changesSummary = safeReadChanges(store, DataTypes.EXERCISE, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary).apply {
            put("session_field_presence", mapToJson(sessionFieldHits))
            put("exercise_types_seen", JSONArray(exerciseTypesSeen.toList()))
            put("gps_route_accessed", false)
        }
    }

    private suspend fun inspectBodyComposition(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.BODY_COMPOSITION.readDataRequestBuilder
            .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal))
            .setOrdering(Ordering.DESC)
            .setLimit(50)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        for (dp in points) {
            if (dp.getValue(DataType.BodyCompositionType.WEIGHT) != null) inc(fieldHits, "WEIGHT")
            if (dp.getValue(DataType.BodyCompositionType.HEIGHT) != null) inc(fieldHits, "HEIGHT")
            if (dp.getValue(DataType.BodyCompositionType.BODY_FAT) != null) inc(fieldHits, "BODY_FAT")
            if (dp.getValue(DataType.BodyCompositionType.SKELETAL_MUSCLE) != null) inc(fieldHits, "SKELETAL_MUSCLE")
            if (dp.getValue(DataType.BodyCompositionType.MUSCLE_MASS) != null) inc(fieldHits, "MUSCLE_MASS")
            if (dp.getValue(DataType.BodyCompositionType.BASAL_METABOLIC_RATE) != null) inc(fieldHits, "BASAL_METABOLIC_RATE")
            if (dp.getValue(DataType.BodyCompositionType.BODY_FAT_MASS) != null) inc(fieldHits, "BODY_FAT_MASS")
            if (dp.getValue(DataType.BodyCompositionType.FAT_FREE_MASS) != null) inc(fieldHits, "FAT_FREE_MASS")
            if (dp.getValue(DataType.BodyCompositionType.FAT_FREE) != null) inc(fieldHits, "FAT_FREE")
            if (dp.getValue(DataType.BodyCompositionType.SKELETAL_MUSCLE_MASS) != null) inc(fieldHits, "SKELETAL_MUSCLE_MASS")
            if (dp.getValue(DataType.BodyCompositionType.TOTAL_BODY_WATER) != null) inc(fieldHits, "TOTAL_BODY_WATER")
            if (dp.getValue(DataType.BodyCompositionType.BODY_MASS_INDEX) != null) inc(fieldHits, "BODY_MASS_INDEX")
        }
        val changesSummary = safeReadChanges(store, DataTypes.BODY_COMPOSITION, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary)
    }

    private suspend fun inspectNutrition(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.NUTRITION.readDataRequestBuilder
            .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal))
            .setOrdering(Ordering.DESC)
            .setLimit(100)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        for (dp in points) {
            if (dp.getValue(DataType.NutritionType.MEAL_TYPE) != null) inc(fieldHits, "MEAL_TYPE")
            if (dp.getValue(DataType.NutritionType.CALORIES) != null) inc(fieldHits, "CALORIES")
            if (!dp.getValue(DataType.NutritionType.TITLE).isNullOrBlank()) inc(fieldHits, "TITLE_PRESENT_REDACTED")
            if (dp.getValue(DataType.NutritionType.TOTAL_FAT) != null) inc(fieldHits, "TOTAL_FAT")
            if (dp.getValue(DataType.NutritionType.SATURATED_FAT) != null) inc(fieldHits, "SATURATED_FAT")
            if (dp.getValue(DataType.NutritionType.POLYSATURATED_FAT) != null) inc(fieldHits, "POLYSATURATED_FAT")
            if (dp.getValue(DataType.NutritionType.MONOSATURATED_FAT) != null) inc(fieldHits, "MONOSATURATED_FAT")
            if (dp.getValue(DataType.NutritionType.TRANS_FAT) != null) inc(fieldHits, "TRANS_FAT")
            if (dp.getValue(DataType.NutritionType.CARBOHYDRATE) != null) inc(fieldHits, "CARBOHYDRATE")
            if (dp.getValue(DataType.NutritionType.DIETARY_FIBER) != null) inc(fieldHits, "DIETARY_FIBER")
            if (dp.getValue(DataType.NutritionType.SUGAR) != null) inc(fieldHits, "SUGAR")
            if (dp.getValue(DataType.NutritionType.PROTEIN) != null) inc(fieldHits, "PROTEIN")
            if (dp.getValue(DataType.NutritionType.CHOLESTEROL) != null) inc(fieldHits, "CHOLESTEROL")
            if (dp.getValue(DataType.NutritionType.SODIUM) != null) inc(fieldHits, "SODIUM")
            if (dp.getValue(DataType.NutritionType.POTASSIUM) != null) inc(fieldHits, "POTASSIUM")
            if (dp.getValue(DataType.NutritionType.VITAMIN_A) != null) inc(fieldHits, "VITAMIN_A")
            if (dp.getValue(DataType.NutritionType.VITAMIN_C) != null) inc(fieldHits, "VITAMIN_C")
            if (dp.getValue(DataType.NutritionType.CALCIUM) != null) inc(fieldHits, "CALCIUM")
            if (dp.getValue(DataType.NutritionType.IRON) != null) inc(fieldHits, "IRON")
        }
        val changesSummary = safeReadChanges(store, DataTypes.NUTRITION, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary)
    }

    private suspend fun inspectWaterIntake(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.WATER_INTAKE.readDataRequestBuilder
            .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal))
            .setOrdering(Ordering.DESC)
            .setLimit(100)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        for (dp in points) {
            if (dp.getValue(DataType.WaterIntakeType.AMOUNT) != null) inc(fieldHits, "AMOUNT")
        }
        val changesSummary = safeReadChanges(store, DataTypes.WATER_INTAKE, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary)
    }

    private suspend fun inspectSkinTemperature(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.SKIN_TEMPERATURE.readDataRequestBuilder
            .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal))
            .setOrdering(Ordering.DESC)
            .setLimit(50)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        var seriesEntriesTotal = 0
        for (dp in points) {
            if (dp.getValue(DataType.SkinTemperatureType.SKIN_TEMPERATURE) != null) inc(fieldHits, "SKIN_TEMPERATURE")
            if (dp.getValue(DataType.SkinTemperatureType.MIN_SKIN_TEMPERATURE) != null) inc(fieldHits, "MIN_SKIN_TEMPERATURE")
            if (dp.getValue(DataType.SkinTemperatureType.MAX_SKIN_TEMPERATURE) != null) inc(fieldHits, "MAX_SKIN_TEMPERATURE")
            val series: List<SkinTemperature>? = dp.getValue(DataType.SkinTemperatureType.SERIES_DATA)
            if (!series.isNullOrEmpty()) {
                inc(fieldHits, "SERIES_DATA")
                seriesEntriesTotal += series.size
            }
        }
        val changesSummary = safeReadChanges(store, DataTypes.SKIN_TEMPERATURE, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary).apply {
            put("series_entries_total", seriesEntriesTotal)
        }
    }

    private suspend fun inspectBodyTemperature(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.BODY_TEMPERATURE.readDataRequestBuilder
            .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal))
            .setOrdering(Ordering.DESC)
            .setLimit(50)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        for (dp in points) {
            if (dp.getValue(DataType.BodyTemperatureType.BODY_TEMPERATURE) != null) inc(fieldHits, "BODY_TEMPERATURE")
        }
        val changesSummary = safeReadChanges(store, DataTypes.BODY_TEMPERATURE, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary)
    }

    private suspend fun inspectBloodOxygen(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.BLOOD_OXYGEN.readDataRequestBuilder
            .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal))
            .setOrdering(Ordering.DESC)
            .setLimit(100)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        var seriesEntriesTotal = 0
        for (dp in points) {
            if (dp.getValue(DataType.BloodOxygenType.OXYGEN_SATURATION) != null) inc(fieldHits, "OXYGEN_SATURATION")
            if (dp.getValue(DataType.BloodOxygenType.MIN_OXYGEN_SATURATION) != null) inc(fieldHits, "MIN_OXYGEN_SATURATION")
            if (dp.getValue(DataType.BloodOxygenType.MAX_OXYGEN_SATURATION) != null) inc(fieldHits, "MAX_OXYGEN_SATURATION")
            val series: List<OxygenSaturation>? = dp.getValue(DataType.BloodOxygenType.SERIES_DATA)
            if (!series.isNullOrEmpty()) {
                inc(fieldHits, "SERIES_DATA")
                seriesEntriesTotal += series.size
            }
        }
        val changesSummary = safeReadChanges(store, DataTypes.BLOOD_OXYGEN, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary).apply {
            put("series_entries_total", seriesEntriesTotal)
            put("substitutes_mode2_live_spo2", false)
        }
    }

    private suspend fun inspectBloodGlucose(
        store: HealthDataStore,
        shelf: JSONObject,
        startLocal: LocalDateTime,
        nowLocal: LocalDateTime,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val req = DataTypes.BLOOD_GLUCOSE.readDataRequestBuilder
            .setLocalTimeFilter(LocalTimeFilter.of(startLocal, nowLocal))
            .setOrdering(Ordering.DESC)
            .setLimit(100)
            .build()
        val points = store.readData(req).dataList
        val fieldHits = linkedMapOf<String, Int>()
        var seriesEntriesTotal = 0
        for (dp in points) {
            if (dp.getValue(DataType.BloodGlucoseType.GLUCOSE_LEVEL) != null) inc(fieldHits, "GLUCOSE_LEVEL")
            val series: List<BloodGlucose>? = dp.getValue(DataType.BloodGlucoseType.SERIES_DATA)
            if (!series.isNullOrEmpty()) {
                inc(fieldHits, "SERIES_DATA")
                seriesEntriesTotal += series.size
            }
            if (dp.getValue(DataType.BloodGlucoseType.MEASUREMENT_TYPE) != null) inc(fieldHits, "MEASUREMENT_TYPE")
            if (dp.getValue(DataType.BloodGlucoseType.SAMPLE_SOURCE_TYPE) != null) inc(fieldHits, "SAMPLE_SOURCE_TYPE")
            if (dp.getValue(DataType.BloodGlucoseType.MEAL_TIME) != null) inc(fieldHits, "MEAL_TIME")
            if (dp.getValue(DataType.BloodGlucoseType.MEAL_STATUS) != null) inc(fieldHits, "MEAL_STATUS")
            if (dp.getValue(DataType.BloodGlucoseType.INSULIN_INJECTED) != null) inc(fieldHits, "INSULIN_INJECTED")
            if (dp.getValue(DataType.BloodGlucoseType.MEDICATION_TAKEN) != null) inc(fieldHits, "MEDICATION_TAKEN")
        }
        val changesSummary = safeReadChanges(store, DataTypes.BLOOD_GLUCOSE, changeStart, nowInstant)
        return populatePointShelf(shelf, points, fieldHits, changesSummary).apply {
            put("series_entries_total", seriesEntriesTotal)
        }
    }

    private suspend fun safeReadChanges(
        store: HealthDataStore,
        dataType: DataType.ChangeReadable<HealthDataPoint>,
        changeStart: Instant,
        nowInstant: Instant,
    ): JSONObject {
        val out = JSONObject()
        try {
            val req = dataType.changedDataRequestBuilder
                .setChangeTimeFilter(InstantTimeFilter.of(changeStart, nowInstant))
                .setPageSize(100)
                .build()
            val resp = store.readChanges(req)
            var upserts = 0
            var deletes = 0
            for (ch in resp.dataList) {
                when (ch.changeType) {
                    ChangeType.UPSERT -> upserts++
                    ChangeType.DELETE -> deletes++
                }
            }
            out.put("status", "OK")
            out.put("upsert_count", upserts)
            out.put("delete_count", deletes)
            out.put("has_next_page", !resp.pageToken.isNullOrBlank())
        } catch (t: Throwable) {
            val c = SamsungHealthDataPilotSdkRegistry.classifyException(t)
            out.put("status", c.status.name)
            out.put("error_code", c.errorCode ?: JSONObject.NULL)
            out.put("error_code_name", c.errorCodeName)
            out.put("message", c.message)
        }
        return out
    }

    private fun populatePointShelf(
        shelf: JSONObject,
        points: List<HealthDataPoint>,
        fieldHits: Map<String, Int>,
        changesSummary: JSONObject,
    ): JSONObject {
        val status = SamsungHealthDataPilotConfig.classifyMetricStatus(
            supported = true,
            permissionGranted = true,
            hasError = false,
            recordCount = points.size,
        )
        val appIds = linkedSetOf<String>()
        val deviceHashes = linkedSetOf<String>()
        val zoneOffsets = linkedSetOf<String>()
        var oldestStart: Instant? = null
        var newestStart: Instant? = null
        var updateTimePresent = 0

        for (dp in points) {
            dp.dataSource?.appId?.takeIf { it.isNotBlank() }?.let { appIds.add(it) }
            SamsungHealthDataPilotConfig.hashIdentifier(dp.dataSource?.deviceId)?.let { deviceHashes.add(it) }
            dp.zoneOffset?.id?.let { zoneOffsets.add(it) }
            if (dp.updateTime != null) updateTimePresent++
            val st = dp.startTime
            if (oldestStart == null || st.isBefore(oldestStart)) oldestStart = st
            if (newestStart == null || st.isAfter(newestStart)) newestStart = st
        }

        val sampleProvenance = JSONArray()
        points.take(2).forEach { dp ->
            sampleProvenance.put(JSONObject().apply {
                put("uid_hash", SamsungHealthDataPilotConfig.hashIdentifier(dp.uid) ?: JSONObject.NULL)
                put("start_time_utc", dp.startTime.toString())
                put("end_time_utc", dp.endTime?.toString() ?: JSONObject.NULL)
                put("update_time_utc", dp.updateTime?.toString() ?: JSONObject.NULL)
                put("zone_offset", dp.zoneOffset?.id ?: JSONObject.NULL)
                put("source_app_id", dp.dataSource?.appId ?: JSONObject.NULL)
                put("source_device_hash", SamsungHealthDataPilotConfig.hashIdentifier(dp.dataSource?.deviceId) ?: JSONObject.NULL)
            })
        }

        return shelf.apply {
            put("status", status.name)
            put("record_count", points.size)
            put("field_presence_counts", mapToJson(fieldHits))
            put("source_app_ids", JSONArray(appIds.toList()))
            put("source_device_hashes", JSONArray(deviceHashes.toList()))
            put("zone_offsets", JSONArray(zoneOffsets.toList()))
            put("update_time_present_count", updateTimePresent)
            put("oldest_start_utc", oldestStart?.toString() ?: JSONObject.NULL)
            put("newest_start_utc", newestStart?.toString() ?: JSONObject.NULL)
            put("redacted_provenance_samples", sampleProvenance)
            put("read_changes_7d", changesSummary)
        }
    }

    private fun baseShelfJson(spec: SamsungHealthDataPilotConfig.VirtualMetricShelfSpec): JSONObject =
        JSONObject().apply {
            put("data_type_key", spec.dataTypeKey)
            put("canonical_metric", spec.canonicalMetric)
            put("units", JSONArray(spec.units))
            put("aggregation_semantics", spec.aggregationSemantics.wireName)
            put("external_id_prefix", spec.externalIdPrefix)
            put("transport_origin", SamsungHealthDataPilotConfig.TRANSPORT_ORIGIN)
            put("is_aggregate_only", spec.isAggregateOnly)
            put("supports_read_changes", spec.supportsReadChanges)
            put("official_fields", JSONArray(spec.officialFields))
            put("official_aggregate_ops", JSONArray(spec.aggregateOperations))
        }

    private fun buildStatusOnlyShelf(
        spec: SamsungHealthDataPilotConfig.VirtualMetricShelfSpec,
        status: SamsungHealthDataPilotConfig.MetricDiagnosticStatus,
        reason: String,
        errorObj: SamsungHealthDataPilotSdkRegistry.ClassifiedSdkError? = null,
    ): JSONObject = baseShelfJson(spec).apply {
        put("status", status.name)
        put("record_count", 0)
        put("reason", reason)
        if (errorObj != null) {
            put("error", JSONObject().apply {
                put("class", errorObj.errorClass)
                put("code", errorObj.errorCode ?: JSONObject.NULL)
                put("code_name", errorObj.errorCodeName)
                put("message", errorObj.message)
            })
        }
    }

    private fun querySamsungHealthVersion(context: Context): String? = try {
        val pm = context.applicationContext.packageManager
        val info = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            pm.getPackageInfo(
                SamsungHealthDataPilotConfig.SAMSUNG_HEALTH_PACKAGE,
                PackageManager.PackageInfoFlags.of(0),
            )
        } else {
            @Suppress("DEPRECATION")
            pm.getPackageInfo(SamsungHealthDataPilotConfig.SAMSUNG_HEALTH_PACKAGE, 0)
        }
        info.versionName
    } catch (_: Exception) {
        null
    }

    private fun persistPrivateReport(context: Context, fileName: String, content: String): File {
        val dir = File(context.applicationContext.filesDir, REPORT_DIR)
        if (!dir.exists()) dir.mkdirs()
        val target = File(dir, fileName)
        target.writeText(content, Charsets.UTF_8)
        return target
    }

    private fun inc(map: MutableMap<String, Int>, key: String) {
        map[key] = (map[key] ?: 0) + 1
    }

    private fun mapToJson(map: Map<String, Int>): JSONObject = JSONObject().apply {
        map.forEach { (k, v) -> put(k, v) }
    }

    private fun sumLongToday(items: List<Pair<LocalDateTime, Long>>): Long {
        val today = LocalDate.now()
        return items.filter { it.first.toLocalDate() == today }.sumOf { it.second }
    }

    private fun findLongToday(items: List<Pair<LocalDateTime, Long>>): Long? {
        val today = LocalDate.now()
        return items.firstOrNull { it.first.toLocalDate() == today }?.second
    }

    private fun sumFloatToday(items: List<Pair<LocalDateTime, Float>>): Double {
        val today = LocalDate.now()
        return items.filter { it.first.toLocalDate() == today }.sumOf { it.second.toDouble() }
    }

    private fun findFloatToday(items: List<Pair<LocalDateTime, Float>>): Double? {
        val today = LocalDate.now()
        return items.firstOrNull { it.first.toLocalDate() == today }?.second?.toDouble()
    }
}
